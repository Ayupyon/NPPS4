"""Compile, validate and atomically activate local static-asset overlays."""

import contextlib
import copy
import fcntl
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid

import httpx

from . import compile_events, compile_items, compile_songs, compile_units, compiler_support, overlay_store, previews
from ..config import config
from ..download import event_presentation
from ..system import item_catalog, score_match, song_catalog, team_duty_drops, unit_catalog
from ..system.events import schedule

from typing import Any

_LOCKS: dict[pathlib.Path, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class ApplyError(RuntimeError):
    """The candidate could not be activated safely."""


def _lock_for(path: pathlib.Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(path.resolve(), threading.Lock())


def _directory(path: pathlib.Path) -> None:
    if path.is_symlink():
        raise ApplyError(f"Compiled directory must not be a symlink: {path}")
    path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise ApplyError(f"Compiled directory is not a directory: {path}")


@contextlib.contextmanager
def _apply_lock(compiled_dir: pathlib.Path):
    _directory(compiled_dir)
    with _lock_for(compiled_dir):
        lock = compiled_dir / ".apply.lock"
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(lock, flags, 0o600)
        except OSError as error:
            raise ApplyError(f"Cannot safely open apply lock: {error}") from error
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ApplyError("Apply lock must be a regular file")
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            releases = compiled_dir / "releases"
            _directory(releases)
            yield releases
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def _atomic_file(path: pathlib.Path, content: bytes) -> None:
    if path.is_symlink():
        raise ApplyError(f"Refusing to replace symlinked file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    permissions = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".apply-", delete=False) as stream:
        temporary = pathlib.Path(stream.name)
        try:
            os.fchmod(stream.fileno(), permissions)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _pointer(path: pathlib.Path, releases: pathlib.Path) -> pathlib.Path | None:
    if not path.is_symlink():
        if path.exists():
            raise ApplyError(f"Release pointer is not a symlink: {path}")
        return None
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ApplyError(f"Invalid release pointer: {path}") from error
    if not target.is_relative_to(releases.resolve()) or target.parent != releases.resolve() or not target.is_dir():
        raise ApplyError(f"Release pointer escapes releases directory: {path}")
    return target


def _swap(path: pathlib.Path, target: pathlib.Path | None) -> None:
    if path.exists() and not path.is_symlink():
        raise ApplyError(f"Release pointer is not a symlink: {path}")
    if target is None:
        path.unlink(missing_ok=True)
        return
    temporary = path.parent / f".link-{uuid.uuid4().hex}"
    try:
        temporary.symlink_to(os.path.relpath(target.resolve(), path.parent.resolve()), target_is_directory=True)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _status(compiled: pathlib.Path, state: str, generation: str, revision: int, error: str | None = None) -> None:
    payload: dict[str, Any] = {"state": state, "generation": generation, "revision": revision}
    if error is not None:
        payload["error"] = error
    _atomic_file(compiled / "apply-status.json", compiler_support.json_bytes(payload))


def _validate_token(path: pathlib.Path) -> list[str]:
    if path.is_symlink():
        raise ApplyError("Restart token must not be a symlink")
    if not path.is_file():
        raise ApplyError("Restart token file must already contain a configuration fingerprint")
    try:
        lines = path.read_text().splitlines()
    except OSError as error:
        raise ApplyError(f"Restart token file is not readable: {error}") from error
    if not lines or not lines[0]:
        raise ApplyError("Restart token is missing its configuration fingerprint")
    return lines


def _update_token(path: pathlib.Path, generation: str | None) -> None:
    lines = _validate_token(path)
    lines = [lines[0], f"assets-revision={generation or ''}", *lines[2:]]
    _atomic_file(path, ("\n".join(lines) + "\n").encode())


def _wait_for_health(url: str, generation: str, timeout: float, interval: float) -> None:
    deadline = time.monotonic() + timeout
    error = "health endpoint did not report the active generation"
    while True:
        try:
            response = httpx.get(url, timeout=min(2.0, max(0.1, timeout)), follow_redirects=False)
            if response.status_code == 200 and response.json().get("revision") == generation:
                return
            error = f"health endpoint returned status {response.status_code} without the expected revision"
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exception:
            error = str(exception)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ApplyError(f"Health check failed: {error}")
        time.sleep(min(interval, remaining))


def _clear_caches() -> None:
    for module in (
        unit_catalog,
        item_catalog,
        song_catalog,
        event_presentation,
        schedule,
    ):
        for value in vars(module).values():
            if getattr(value, "__module__", None) == module.__name__ and callable(getattr(value, "cache_clear", None)):
                value.cache_clear()
    score_match.refresh_shared_rules()
    team_duty_drops.refresh_table()
    previews.clear_caches()


def _verify_release(root: pathlib.Path, modules: dict[str, Any]) -> None:
    found = {path.name for path in root.iterdir() if path.is_dir()}
    if found != set(modules):
        raise ApplyError("Release modules differ from the generated manifest")
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ApplyError(f"Symlink inside compiled release: {path}")
        if path.is_file() and (path.suffix == ".sqlite" or path.name.endswith(".db_")):
            with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
                if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ApplyError(f"SQLite integrity check failed: {path}")


def _domain_hashes(entries: list[dict[str, Any]]) -> dict[str, str]:
    result = {}
    for domain in sorted(overlay_store.DOMAINS):
        records = [
            {key: entry[key] for key in ("kind", "entry_key", "payload", "blob_refs", "gameplay_affecting")}
            for entry in entries
            if entry["domain"] == domain
        ]
        if records:
            result[domain] = hashlib.sha256(compiler_support.json_bytes(records)).hexdigest()
    return result


def _unit_projection(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if entry is None:
        return None
    document, sources, references = compiler_support.entry_document(entry)
    record = copy.deepcopy(document)
    for key in ("metadata", "assets", "asset_blobs", "blobs"):
        record.pop(key, None)
    if entry["kind"] == "override":
        if not any(record.get(key) for key in ("changes", "growth", "skillTemplate", "asset_overrides")):
            return None
        overrides = record.get("asset_overrides") or {}
        record["asset_overrides"] = {
            key: compiler_support.blob_digest(value, sources, references) for key, value in overrides.items()
        }
    elif entry["kind"] == "custom":
        art = record.get("art", {})
        frames = record.get("frames", {})
        for slot, frame in list(frames.items()):
            if isinstance(frame, dict) and frame.get("mode") == "crop":
                digest = compiler_support.blob_digest(frame.get("rendered"), sources, references)
                art[slot] = digest
                frames[slot] = {"mode": "crop", "rendered": digest}
            else:
                frames.pop(slot)
        if not frames:
            record.pop("frames", None)
    return record


def _gameplay_delta(entries: list[dict[str, Any]], applied: list[dict[str, Any]]) -> bool:
    def keyed(values: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
        return {(entry["domain"], entry["kind"], entry["entry_key"]): entry for entry in values}

    current, previous = keyed(entries), keyed(applied)
    dirty = False
    for key in current.keys() | previous.keys():
        new, old = current.get(key), previous.get(key)
        if key[0] == "units":
            changed = _unit_projection(new) != _unit_projection(old)
            affects_gameplay = changed
        else:
            changed = (
                new is None or old is None or (new["payload"], new["blob_refs"]) != (old["payload"], old["blob_refs"])
            )
            affects_gameplay = changed and bool(
                (new or {}).get("gameplay_affecting") or (old or {}).get("gameplay_affecting")
            )
        if not changed:
            continue
        if new is not None and not new["gameplay_affecting"]:
            document, _, _ = compiler_support.entry_document(new)
            if (
                key[0] in ("items", "songs")
                or key[0] == "units"
                and affects_gameplay
                or key[0] == "events"
                and (key[1] == "publication" or document.get("publication"))
            ):
                raise ApplyError("Gameplay or client asset changes cannot be marked admin-only")
        dirty |= affects_gameplay
    return dirty


def _cross_validate(base: pathlib.Path, generation: pathlib.Path) -> None:
    songs = generation / "songs/live.db_"
    if not songs.is_file():
        return
    items_directory = generation / "items" if (generation / "items").is_dir() else base / "items"
    units_directory = generation / "units" if (generation / "units").is_dir() else base / "units"
    with contextlib.closing(sqlite3.connect(songs.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        references = connection.execute(
            "SELECT DISTINCT add_type,item_id FROM live_goal_reward_m WHERE add_type IN (1000,1001,8000)"
        ).fetchall()
    if not references:
        return
    item_references = [(kind, identity) for kind, identity in references if kind in (1000, 8000)]
    if item_references:
        item_meta = json.loads(compiler_support.source_file(items_directory, "catalog_meta.json").read_bytes())
        for kind, identity in item_references:
            category = "general" if kind == 1000 else "recovery"
            document = item_meta["documents"][category].get(str(identity))
            if not document or document.get("archived"):
                raise ApplyError(f"Song reward refers to an unavailable {category} item: {identity}")
    unit_references = [identity for kind, identity in references if kind == 1001]
    if unit_references:
        units_path = compiler_support.source_file(units_directory, "unit_catalog.sqlite")
        with contextlib.closing(sqlite3.connect(units_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            for identity in unit_references:
                if (
                    identity == 3989
                    or not connection.execute("SELECT 1 FROM units WHERE unit_id=?", (identity,)).fetchone()
                ):
                    raise ApplyError(f"Song reward refers to an unavailable unit: {identity}")


def _build(
    store: overlay_store.OverlayStore,
    base: pathlib.Path,
    compiled: pathlib.Path,
    releases: pathlib.Path,
    expected_revision: int,
    *,
    entries_override: list[dict[str, Any]] | None = None,
    generation_revision: int | None = None,
    rebuild_previews: bool = True,
) -> tuple[pathlib.Path, str, dict[str, str], bool]:
    status = store.get_status()
    if status["staged_revision"] != expected_revision:
        raise overlay_store.ConflictError("Staged revision has changed", current_revision=status["staged_revision"])
    label_revision = expected_revision if generation_revision is None else generation_revision
    generation = f"r{label_revision}-{uuid.uuid4().hex}"
    stage = releases / generation
    stage.mkdir()
    try:
        with store.preview_sources() as (revision, staged_entries, read_blob):
            if revision != expected_revision:
                raise overlay_store.ConflictError("Staged revision has changed", current_revision=revision)
            entries = staged_entries if entries_override is None else entries_override
            gameplay_changed = _gameplay_delta(entries, store.get_applied_entries())
            modules: dict[str, Any] = {}
            grouped = {
                domain: [entry for entry in entries if entry["domain"] == domain] for domain in overlay_store.DOMAINS
            }
            for name, builder in (
                ("units", compile_units.compile_units),
                ("items", compile_items.compile_items),
                ("songs", compile_songs.compile_songs),
            ):
                if grouped[name] and builder(base, stage / name, grouped[name], read_blob, generation) is not None:
                    modules[name] = {}
            if (
                grouped["events"]
                and compile_events.compile_events(
                    base,
                    stage / "events",
                    grouped["events"],
                    read_blob,
                    generation,
                    generation_dir=stage,
                    next_event_id=store.get_meta("next_event_id"),
                )
                is not None
            ):
                modules["events"] = {}
            hashes = _domain_hashes(entries)
        if rebuild_previews:
            previews.rebuild_staged_previews(store, base, compiled)
        compiler_support.write_json(
            stage / "manifest.json", {"schema_version": 2, "generation": generation, "modules": modules}
        )
        _verify_release(stage, modules)
        _cross_validate(base, stage)
        current_revision = store.get_meta("staged_revision")
        if current_revision != expected_revision:
            raise overlay_store.ConflictError(
                "Staged revision changed during compilation", current_revision=current_revision
            )
        return stage, generation, hashes, gameplay_changed
    except BaseException:
        shutil.rmtree(stage)
        raise


def _prune(releases: pathlib.Path, retained: set[pathlib.Path]) -> None:
    for path in releases.iterdir():
        if path.is_symlink():
            raise ApplyError(f"Symlink inside releases directory: {path}")
        if path.is_dir() and path.resolve() not in retained:
            shutil.rmtree(path)


def _apply_locked(
    store: overlay_store.OverlayStore,
    expected_revision: int,
    base: pathlib.Path,
    compiled: pathlib.Path,
    releases: pathlib.Path,
    token: pathlib.Path | None,
    health_url: str,
    health_timeout: float,
    health_interval: float,
    *,
    entries_override: list[dict[str, Any]] | None = None,
    rollback_snapshot_id: int | None = None,
) -> dict[str, Any]:
    current, previous = compiled / "current", compiled / ".previous-1"
    prior = _pointer(current, releases)
    old_previous = _pointer(previous, releases)
    target_revision = expected_revision if rollback_snapshot_id is None else expected_revision + 1
    try:
        stage, generation, hashes, gameplay_changed = _build(
            store,
            base,
            compiled,
            releases,
            expected_revision,
            entries_override=entries_override,
            generation_revision=target_revision,
            rebuild_previews=rollback_snapshot_id is None,
        )
    except overlay_store.ConflictError:
        raise
    except Exception as error:
        raise ApplyError(f"Overlay compilation failed: {error}") from error
    if gameplay_changed and token is not None:
        try:
            _validate_token(token)
        except Exception:
            if stage.exists():
                shutil.rmtree(stage)
            raise
    swapped = False
    token_updated = False
    try:
        _status(compiled, "checking", generation, target_revision)
        _swap(previous, prior)
        _swap(current, stage)
        swapped = True
        _clear_caches()
        if gameplay_changed and token is not None:
            _update_token(token, generation)
            token_updated = True
        if gameplay_changed and health_url:
            _wait_for_health(health_url, generation, health_timeout, health_interval)
        if rollback_snapshot_id is None:
            snapshot = store.record_applied_snapshot(
                generation, hashes, {"gameplay_changed": gameplay_changed}, expected_revision=expected_revision
            )
            result_revision = expected_revision
        else:
            committed = store.commit_rollback_snapshot(
                expected_revision,
                rollback_snapshot_id,
                generation,
                hashes,
                {"gameplay_changed": gameplay_changed},
            )
            snapshot = committed["snapshot_id"]
            result_revision = committed["staged_revision"]
        _status(compiled, "active", generation, result_revision)
    except Exception as error:
        rollback_error: str | None = None
        if swapped:
            _swap(current, prior)
            _swap(previous, old_previous)
            if token_updated and token is not None:
                try:
                    _update_token(token, prior.name if prior is not None else None)
                except Exception as token_error:
                    rollback_error = str(token_error)
            _clear_caches()
            message = str(error) if rollback_error is None else f"{error}; token rollback failed: {rollback_error}"
            _status(compiled, "rolled_back", generation, target_revision, message)
        else:
            _swap(previous, old_previous)
            _status(compiled, "rolled_back", generation, target_revision, str(error))
        if stage.exists():
            shutil.rmtree(stage)
        if isinstance(error, overlay_store.ConflictError):
            raise
        message = str(error) if rollback_error is None else f"{error}; token rollback failed: {rollback_error}"
        raise ApplyError(f"Activation rolled back: {message}") from error
    retained = {stage.resolve()}
    if prior is not None:
        retained.add(prior.resolve())
    _prune(releases, retained)
    return {
        "generation": generation,
        "revision": result_revision,
        "snapshot_id": snapshot,
        "gameplay_changed": gameplay_changed,
        "modules": sorted(json.loads((stage / "manifest.json").read_bytes())["modules"]),
    }


def apply_overlays(
    store: overlay_store.OverlayStore,
    expected_revision: int,
    *,
    base_dir: pathlib.Path | None = None,
    compiled_dir: pathlib.Path | None = None,
    restart_token_file: pathlib.Path | None = None,
    health_url: str | None = None,
    health_timeout: float = 30.0,
    health_interval: float = 0.25,
) -> dict[str, Any]:
    base = pathlib.Path(base_dir) if base_dir is not None else config.get_base_assets_directory()
    if base is None or not base.is_dir():
        raise ApplyError("An installed base assets directory is required")
    compiled = pathlib.Path(compiled_dir) if compiled_dir is not None else config.get_compiled_assets_directory()
    token = pathlib.Path(restart_token_file) if restart_token_file is not None else config.get_restart_token_file()
    url = health_url if health_url is not None else config.get_npps4_health_url()
    if health_timeout < 0 or health_interval <= 0:
        raise ValueError("Invalid health polling timing")
    with _apply_lock(compiled) as releases:
        return _apply_locked(
            store, expected_revision, base, compiled, releases, token, url, health_timeout, health_interval
        )


def discard_overlays(
    store: overlay_store.OverlayStore,
    expected_revision: int,
    *,
    base_dir: pathlib.Path | None = None,
    compiled_dir: pathlib.Path | None = None,
) -> int:
    base = pathlib.Path(base_dir) if base_dir is not None else config.get_base_assets_directory()
    compiled = pathlib.Path(compiled_dir) if compiled_dir is not None else config.get_compiled_assets_directory()
    with _apply_lock(compiled):
        revision = store.discard_staged(expected_revision)
        previews.rebuild_staged_previews(store, base, compiled)
        return revision


def rollback_overlays(
    store: overlay_store.OverlayStore,
    expected_revision: int,
    snapshot_id: int | None = None,
    *,
    base_dir: pathlib.Path | None = None,
    compiled_dir: pathlib.Path | None = None,
    restart_token_file: pathlib.Path | None = None,
    health_url: str | None = None,
    health_timeout: float = 30.0,
    health_interval: float = 0.25,
) -> dict[str, Any]:
    if health_timeout < 0 or health_interval <= 0:
        raise ValueError("Invalid health polling timing")
    base = pathlib.Path(base_dir) if base_dir is not None else config.get_base_assets_directory()
    if base is None or not base.is_dir():
        raise ApplyError("An installed base assets directory is required")
    compiled = pathlib.Path(compiled_dir) if compiled_dir is not None else config.get_compiled_assets_directory()
    token = pathlib.Path(restart_token_file) if restart_token_file is not None else config.get_restart_token_file()
    url = health_url if health_url is not None else config.get_npps4_health_url()
    with _apply_lock(compiled) as releases:
        current_revision = store.get_meta("staged_revision")
        if type(expected_revision) is not int or current_revision != expected_revision:
            raise overlay_store.ConflictError("Staged revision has changed", current_revision=current_revision)
        try:
            target = store.peek_snapshot(snapshot_id)
        except ValueError as error:
            raise LookupError(str(error)) from error
        result = _apply_locked(
            store,
            expected_revision,
            base,
            compiled,
            releases,
            token,
            url,
            health_timeout,
            health_interval,
            entries_override=target["entries"],
            rollback_snapshot_id=target["snapshot_id"],
        )
        previews.rebuild_staged_previews(store, base, compiled)
        return result

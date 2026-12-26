"""Validate saved event overlays and compile published client releases."""

import collections.abc
import contextlib
import datetime
import hashlib
import json
import pathlib
import re
import sqlite3
import struct

import fastapi

from . import compiler_support, event_artwork, png_validation
from ..admin_api import event_release, events, song_store, song_validation
from ..system import song_catalog

from typing import Any


def _json(value: Any) -> str:
    return compiler_support.json_bytes(value).decode()


def _module(base: pathlib.Path, generation: pathlib.Path, name: str) -> pathlib.Path:
    candidate = generation / name
    return candidate if candidate.is_dir() else base / name


def _references(
    base: pathlib.Path, generation: pathlib.Path
) -> tuple[dict[str, Any], set[str], list[Any], dict[str, Any], dict[str, events.Template]]:
    units = _module(base, generation, "units")
    items = _module(base, generation, "items")
    directory = base / "events"
    with contextlib.closing(
        sqlite3.connect(
            compiler_support.source_file(units, "unit_catalog.sqlite").resolve().as_uri() + "?mode=ro", uri=True
        )
    ) as connection:
        unit_rules = {
            str(identity): [skill or 0, rarity]
            for identity, skill, rarity in connection.execute("SELECT unit_id,skill_id,rarity FROM units")
        }
    metadata = json.loads(compiler_support.source_file(items, "catalog_meta.json").read_bytes())
    item_keys = {
        f"{kind}:{identity}"
        for kind, documents in metadata["documents"].items()
        for identity, document in documents.items()
        if not document["archived"]
    }
    with contextlib.closing(
        sqlite3.connect(
            compiler_support.source_file(directory, "event_catalog.sqlite").resolve().as_uri() + "?mode=ro", uri=True
        )
    ) as connection:
        references = {
            name: json.loads(value)
            for name, value in connection.execute("SELECT reference_id,reference_json FROM reward_references")
        }
        templates = {
            identity: events.Template.model_validate_json(value)
            for identity, value in connection.execute("SELECT template_id,template_json FROM templates")
        }
    prizes = references.get("prizes")
    if not isinstance(prizes, list):
        raise ValueError("Missing event prize references")
    builtins = {
        identity.removeprefix("jp-"): template.model_dump()
        for identity, template in templates.items()
        if identity.startswith("jp-")
    }
    return unit_rules, item_keys, prizes, {"jpRewards": builtins, "prizes": prizes}, templates


def _tracks(base: pathlib.Path, generation: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, list[dict[str, Any]]]:
    directory = _module(base, generation, "songs")
    database = compiler_support.source_file(directory, "live.db_")
    metadata = song_catalog.CatalogMetadata.model_validate_json(
        compiler_support.source_file(directory, "catalog_meta.json").read_bytes()
    )
    with contextlib.closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        tracks = song_store._track_rows(connection)
        settings = song_store._settings(connection)
        song_store._populate_entries(
            connection, (setting for group in settings.values() for setting in group), metadata
        )
        daily = {
            row[0] for row in connection.execute("SELECT DISTINCT live_difficulty_id FROM special_live_rotation_m")
        }
    result = []
    for track in tracks:
        identity = track["live_track_id"]
        if identity in metadata.disabled_track_ids or identity in metadata.archived_track_ids:
            continue
        charts, in_rotation = [], False
        for setting in settings.get(identity, []):
            ids = {entry["live_difficulty_id"] for entry in setting["entries"] if entry["enabled"]}
            if ids:
                in_rotation |= bool(ids & daily)
                chart = {
                    key: setting[key]
                    for key in (
                        "live_setting_id",
                        "difficulty",
                        "stage_level",
                        "attribute_icon_id",
                        "s_rank_combo",
                        "swing_flag",
                        "ac_flag",
                        "live_icon_asset",
                        "notes_setting_asset",
                    )
                }
                chart["live_difficulty_id"] = min(ids)
                charts.append(chart)
        if charts:
            result.append(
                {key: track[key] for key in ("live_track_id", "name", "name_en", "member_category", "live_time")}
                | {"charts": charts, "daily": in_rotation}
            )
    return database, directory / "beatmaps", result


def _artwork(
    identity: str,
    document: dict[str, Any],
    sources: dict[str, Any],
    references: set[str],
    read_blob: collections.abc.Callable[[str], bytes | None],
) -> tuple[dict[str, bytes], dict[str, Any]]:
    art = document.get("art", document.get("artwork", {}))
    if not isinstance(art, dict):
        raise ValueError("Saved event art must map banner and background to source blobs")
    content, metadata = {}, {}
    for role in ("banner", "background"):
        value = art.get(role, sources.get(f"{role}.png", sources.get(role)))
        digest = compiler_support.blob_digest(value, sources, references)
        data = compiler_support.verified_blob(digest, read_blob)
        png_validation.validate_png(data)
        if data[16:24] != struct.pack(">II", 1380, 640):
            raise ValueError("Event artwork must be 1380 x 640 PNG")
        content[role] = data
        metadata[role] = {
            "path": f"events/definitions/{identity}/assets/{role}.png",
            "sha256": digest,
            "size": len(data),
            "width": 1380,
            "height": 640,
        }
    return content, metadata


def _template_slots(template: events.Template, refs: dict[str, Any]) -> set[str]:
    if template.id.startswith("jp-") and (
        template.id != f"jp-{template.k}-{template.variant}" or template.id.removeprefix("jp-") not in refs["jpRewards"]
    ):
        raise ValueError("Unknown built-in event template")
    if template.variant == 9:
        if f"{template.k}-9" not in refs["jpRewards"]:
            raise ValueError("Unsupported no-card template")
        return set()
    count = (1, 2, 4, 1, 2, 1, 0, 7, 3)[template.variant]
    if template.variant == 6:
        count = int(template.people or "4003")
        if not 2 <= count <= 4003:
            raise ValueError("Invalid event template focus count")
    return {f"s{index}" for index in range(1, count + 1)} | {f"a{index}" for index in range(1, 6)}


def _checked_event(
    identity: str,
    document: dict[str, Any],
    sources: dict[str, Any],
    references: set[str],
    read_blob: collections.abc.Callable[[str], bytes | None],
    units: dict[str, Any],
    item_keys: set[str],
    prizes: list[Any],
    refs: dict[str, Any],
    tracks: list[dict[str, Any]],
    event_document: events.Document,
) -> tuple[events.StoredEvent, dict[str, bytes], dict[str, Any]]:
    allowed = set(events.Event.model_fields) | {
        "art",
        "artwork",
        "assets",
        "blobs",
        "asset_blobs",
        "publication",
        "revision",
        "preset",
        "published",
    }
    if set(document) - allowed:
        raise ValueError(f"Unexpected saved event fields: {sorted(set(document) - allowed)}")
    art, asset_metadata = _artwork(identity, document, sources, references, read_blob)
    fields = {key: value for key, value in document.items() if key in events.Event.model_fields}
    record = events.Event.model_validate(fields)
    try:
        bindings = events.validate_event(record, units, refs)
        events.validate_rows(record, item_keys, prizes, bindings)
        events.validate_prize_bindings(record, item_keys, prizes)
        events.validate_songs(record, tracks)
        events.check_policy(record, event_document, refs)
    except fastapi.HTTPException as error:
        raise ValueError(f"Invalid saved event {identity}: {error.detail}") from error
    revision = document.get("revision", 1)
    if type(revision) is not int or revision <= 0:
        raise ValueError("Invalid event saved revision")
    stored = events.StoredEvent.model_validate(
        record.model_dump() | {"revision": revision, "art": events.assets(identity), "preset": document.get("preset")}
    )
    return stored, art, asset_metadata


def _selected_charts(event: events.StoredEvent, tracks: list[dict[str, Any]], beatmaps: pathlib.Path) -> None:
    available = {chart["live_difficulty_id"]: chart for track in tracks for chart in track["charts"]}
    for selected in event_release.charts(event, tracks):
        chart = available[selected["live_difficulty_id"]]
        content = compiler_support.source_file(beatmaps, chart["notes_setting_asset"]).read_bytes()
        song_validation.parse_notes(json.loads(content))


def _validate_saved(
    entries: list[dict[str, Any]],
    base: pathlib.Path,
    generation: pathlib.Path,
    read_blob: collections.abc.Callable[[str], bytes | None],
) -> tuple[
    dict[str, Any],
    dict[str, events.Template],
    dict[str, dict[str, Any]],
    pathlib.Path,
    pathlib.Path,
    list[dict[str, Any]],
]:
    units, item_keys, prizes, refs, templates = _references(base, generation)
    database, beatmaps, tracks = _tracks(base, generation)
    for entry in entries:
        if entry["domain"] != "events" or entry["kind"] not in (
            "event",
            "definition",
            "custom",
            "template",
            "publication",
        ):
            raise ValueError("Unknown event overlay kind")
        if entry["kind"] == "template":
            document, _, _ = compiler_support.entry_document(entry)
            template = events.Template.model_validate(document)
            if template.id != entry["entry_key"]:
                raise ValueError("Event template identity mismatch")
            slots = _template_slots(template, refs)
            try:
                events.validate_rows(template, item_keys, prizes, slots)
            except fastapi.HTTPException as error:
                raise ValueError(f"Invalid event template {template.id}: {error.detail}") from error
            templates[template.id] = template
    event_document = events.Document(
        schema_version=1, base_client_version="59.4", definitions=[], templates=templates, events={}
    )
    saved = {}
    for entry in entries:
        if entry["kind"] not in ("event", "definition", "custom"):
            continue
        identity = entry["entry_key"]
        if re.fullmatch("[a-f0-9]{32}", identity) is None or identity in saved:
            raise ValueError("Invalid or duplicate event identity")
        document, sources, references = compiler_support.entry_document(entry)
        stored, art, asset_metadata = _checked_event(
            identity, document, sources, references, read_blob, units, item_keys, prizes, refs, tracks, event_document
        )
        saved[identity] = {
            "event": stored,
            "art": art,
            "assets": asset_metadata,
            "publication": document.get("publication"),
            "published_requested": document.get("published", False),
            "publication_refs": references,
            "publication_sources": sources,
        }
    publications = {}
    for entry in entries:
        if entry["kind"] == "publication":
            document, sources, references = compiler_support.entry_document(entry)
            if entry["entry_key"] in publications:
                raise ValueError("Duplicate event publication")
            publications[entry["entry_key"]] = (document, sources, references)
    for identity, (publication, sources, references) in publications.items():
        if identity not in saved:
            raise ValueError(f"Publication references an unavailable saved event: {identity}")
        saved[identity]["publication"] = publication
        saved[identity]["publication_sources"] = sources
        saved[identity]["publication_refs"] = references
    for identity, value in saved.items():
        publication = value["publication"]
        if not publication:
            if value["published_requested"]:
                raise ValueError("A published event needs publication metadata")
            continue
        if not isinstance(publication, dict):
            raise ValueError("Invalid publication metadata")
        publication = dict(publication)
        snapshot = publication.pop("snapshot", None)
        for field in ("event_id", "revision", "saved_revision"):
            if type(publication.get(field)) is not int or publication[field] <= 0:
                raise ValueError(f"Invalid publication {field}")
        value["publication"] = publication
        value["runtime_event"], value["runtime_art"] = value["event"], value["art"]
        if snapshot is not None:
            if not isinstance(snapshot, dict):
                raise ValueError("Invalid pinned event snapshot")
            snapshot_document = snapshot.get("document", snapshot)
            snapshot_sources = (
                value["publication_sources"]
                | compiler_support.entry_document({"payload": snapshot, "blob_refs": value["publication_refs"]})[1]
            )
            snapshot_event, snapshot_art, _ = _checked_event(
                identity,
                snapshot_document,
                snapshot_sources,
                value["publication_refs"],
                read_blob,
                units,
                item_keys,
                prizes,
                refs,
                tracks,
                event_document,
            )
            value["runtime_event"], value["runtime_art"] = snapshot_event, snapshot_art
        if publication["saved_revision"] != value["runtime_event"].revision:
            raise ValueError("Publication must retain its pinned saved event revision")
        if publication.get("state") == "published":
            _selected_charts(value["runtime_event"], tracks, beatmaps)
    return saved, templates, refs, database, beatmaps, tracks


def _write_saved_catalog(
    path: pathlib.Path, saved: dict[str, Any], templates: dict[str, events.Template], modified_templates: set[str]
) -> None:
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        for identity, value in sorted(saved.items()):
            event, publication = value["event"], value["publication"] or {}
            if publication and publication.get("state") not in ("published", "withdrawn", "archived"):
                raise ValueError("Invalid event publication state")
            timing = event_release.timeline(event)
            summary_files = events.definition_files(identity, event)
            summary = json.loads(summary_files[f"events/definitions/{identity}/event.json"])
            connection.execute("DELETE FROM event_assets WHERE event_id=?", (identity,))
            connection.execute("DELETE FROM event_details WHERE event_id=?", (identity,))
            connection.execute("DELETE FROM events WHERE event_id=?", (identity,))
            connection.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identity,
                    event.name,
                    event.k,
                    events.KINDS[event.k],
                    event.revision,
                    publication.get("state", "unpublished"),
                    publication.get("event_id"),
                    publication.get("revision"),
                    publication.get("saved_revision"),
                    timing["start_at"],
                    timing["end_at"],
                    timing["settle_until"],
                    timing["close_at"],
                    None,
                    _json(value["assets"]),
                    _json(summary),
                    _json(publication) if publication else None,
                ),
            )
            connection.execute(
                "INSERT INTO event_details VALUES (?,?,?,?,?,?)",
                (
                    identity,
                    _json(event.songs),
                    _json(event.rows),
                    _json(event.rules),
                    _json(event.preset),
                    _json(summary),
                ),
            )
            for role, asset in value["assets"].items():
                connection.execute(
                    "INSERT INTO event_assets VALUES (?,?,?,?,?,?,?)",
                    (identity, role, asset["path"], asset["sha256"], asset["size"], 1380, 640),
                )
        for identity, template in templates.items():
            existing = connection.execute(
                "SELECT source,builtin_json FROM templates WHERE template_id=?", (identity,)
            ).fetchone()
            source, builtin = existing if existing else ("saved", None)
            if identity in modified_templates:
                source = "saved"
            connection.execute(
                "INSERT OR REPLACE INTO templates VALUES (?,?,?,?,?,?)",
                (identity, template.k, template.v, source, _json(template.model_dump()), builtin),
            )
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Invalid compiled event catalog")


def _save_file(root: pathlib.Path, name: str, content: bytes) -> None:
    compiler_support.relative_path(name)
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_bytes(content)


def _validate_publications(installed: dict[str, Any]) -> None:
    seen: set[int] = set()
    windows: dict[str, list[tuple[int, int]]] = {}
    next_event_id = installed.get("next_event_id")
    if type(next_event_id) is not int or next_event_id < 1 or not isinstance(installed.get("entries"), dict):
        raise ValueError("Invalid installed event index")
    for identity, publication in installed["entries"].items():
        if re.fullmatch("[a-f0-9]{32}", identity) is None or not isinstance(publication, dict):
            raise ValueError("Invalid published event identity")
        number, state, kind = publication.get("event_id"), publication.get("state"), publication.get("kind")
        if (
            type(number) is not int
            or not 0 < number < next_event_id
            or number in seen
            or state not in ("published", "withdrawn", "archived")
            or kind not in event_release.KINDS
        ):
            raise ValueError("Invalid or duplicate event publication")
        seen.add(number)
        if state != "published":
            continue
        values = [publication.get(key) for key in ("open_at", "start_at", "end_at", "settle_until", "close_at")]
        if any(type(value) is not int for value in values):
            raise ValueError("Invalid published event timing")
        opening, start, end, settle, close = values
        if not 0 <= opening <= start < end <= settle <= close or any(
            opening < previous_close and previous_open < close
            for previous_open, previous_close in windows.setdefault(kind, [])
        ):
            raise ValueError("Invalid or overlapping event publication windows")
        windows[kind].append((opening, close))


def compile_events(
    base_dir: pathlib.Path,
    output_dir: pathlib.Path,
    entries: list[dict[str, Any]],
    read_blob: collections.abc.Callable[[str], bytes | None],
    generation: str,
    *,
    generation_dir: pathlib.Path | None = None,
    next_event_id: int = 103,
) -> pathlib.Path | None:
    """Validate all saved definitions and materialize published gameplay releases."""
    if not entries:
        return None
    base, output = pathlib.Path(base_dir), pathlib.Path(output_dir)
    candidate = pathlib.Path(generation_dir) if generation_dir is not None else output.parent
    saved, templates, refs, database, beatmaps, tracks = _validate_saved(entries, base, candidate, read_blob)
    published = {identity: value for identity, value in saved.items() if value["publication"]}
    source = base / "events"
    compiler_support.link_tree(source, output)
    (output / "event_catalog.sqlite").unlink()
    compiler_support.clone_database(
        compiler_support.source_file(source, "event_catalog.sqlite"), output / "event_catalog.sqlite"
    )
    _write_saved_catalog(
        output / "event_catalog.sqlite",
        saved,
        templates,
        {entry["entry_key"] for entry in entries if entry["kind"] == "template"},
    )
    if not published:
        return output
    installed = json.loads((output / "installed.json").read_bytes())
    installed["next_event_id"] = max(installed.get("next_event_id", 103), next_event_id)
    schedule = json.loads((output / "schedule.json").read_bytes())
    home = json.loads((output / "event_home.json").read_bytes())
    catalog = json.loads((output / "event_presentation.json").read_bytes())
    files: dict[str, bytes] = {}
    for identity, value in sorted(published.items()):
        publication, event = value["publication"], value["runtime_event"]
        art = value["runtime_art"]
        state = publication.get("state")
        if state not in ("published", "withdrawn", "archived") or event.k >= len(event_release.KINDS):
            raise ValueError("Invalid or unpublished event kind")
        if (
            publication.get("kind") != event_release.KINDS[event.k]
            or type(publication.get("event_id")) is not int
            or not 0 < publication["event_id"] < installed["next_event_id"]
        ):
            raise ValueError("Invalid event publication identity")
        installed["entries"][identity] = publication
        schedule["events"] = [
            item for item in schedule["events"] if item.get("path") != f"definitions/{identity}/runtime.json"
        ]
        home["bindings"].pop(identity, None)
        old_revision = catalog["bindings"].pop(identity, None)
        if old_revision and old_revision not in catalog["bindings"].values():
            catalog["releases"].pop(old_revision, None)
        if state != "published":
            continue
        if not 1 <= len(event.name) <= 60 or any(ord(char) < 32 or char in "{}" for char in event.name):
            raise ValueError("Invalid published event display name")
        timing = event_release.timeline(event)
        if publication.get("terminated"):
            if (
                any(publication.get(key) != timing[key] for key in ("open_at", "start_at", "close_at"))
                or not timing["start_at"] < publication.get("end_at", 0) <= timing["end_at"]
                or not publication["end_at"] <= publication.get("settle_until", 0) <= timing["settle_until"]
            ):
                raise ValueError("Invalid terminated event timing")
        elif any(publication.get(key) != value for key, value in timing.items() if key != "claim_until"):
            raise ValueError("Event publication timing differs from pinned event")
        preset_path = compiler_support.source_file(source, f"presets/{publication['kind']}/default.json")
        preset = event.preset or json.loads(preset_path.read_bytes())
        runtime, rules = event_release.compile_snapshot(
            identity,
            event,
            publication,
            preset,
            tracks,
            art,
            live_database=database,
            beatmaps_dir=beatmaps,
            temporary_root=output,
        )
        root = f"definitions/{identity}"
        for role, content in art.items():
            files[f"{root}/assets/{role}.png"] = content
        binding, assets = event_artwork.package(files, identity, runtime, publication["kind"], catalog)
        home["bindings"][identity] = binding
        if publication["kind"] == "score_match":
            runtime["presentation"]["home_manifest"] = "home.json"
        elif publication["kind"] == "challenge_festival":
            runtime.update(banner_asset=assets["banner"]["path"], background_asset=assets["background"]["path"])
        elif publication["kind"] == "medley_festival":
            runtime["presentation"].update(
                banner=assets["banner"]["path"], background=assets["background"]["path"], title=assets["banner"]["path"]
            )
            runtime["presentation"]["files"] = {
                runtime["presentation"][role]: hashlib.sha256(art[role]).hexdigest()
                for role in ("banner", "background")
            }
        else:
            runtime["presentation"]["banner_asset"] = assets["banner"]["path"]
            if publication["kind"] == "marathon":
                runtime["presentation"]["point_icon_asset"] = assets["token"]["path"]
        files[f"{root}/runtime.json"] = compiler_support.json_bytes(runtime)
        files[f"{root}/rules.json"] = compiler_support.json_bytes(rules)
        schedule["events"].append(
            {
                "path": f"{root}/runtime.json",
                "event_type": publication["kind"],
                "open_at": publication["open_at"],
                "download": binding,
            }
        )
    _validate_publications(installed)
    for name, document in (
        ("installed.json", installed),
        ("schedule.json", schedule),
        ("event_home.json", home),
        ("event_presentation.json", catalog),
        ("score_match_presentation.json", catalog),
    ):
        files[name] = compiler_support.json_bytes(document)
    for name, content in files.items():
        _save_file(output, name, content)
    return output

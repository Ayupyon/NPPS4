"""Read installed administration catalogs without consulting GitHub."""

import collections
import contextlib
import datetime
import json
import pathlib
import re
import sqlite3
import tempfile
import threading
import unicodedata
import urllib.parse

import fastapi

from ..config import config
from ..static_assets import overlay_store

from typing import Any

FACETS = (
    "rarity",
    "color",
    "team",
    "who",
    "sub",
    "subSource",
    "year",
    "tag",
    "album",
    "kind",
    "trigger",
    "effect",
    "lead",
    "bonus",
    "sid",
    "lid",
    "rate",
    "threshold",
)
DEFAULT_KINDS = {"1", "2", "3", "5"}
_UNIT_CATALOG_LOCK = threading.RLock()
_UNIT_CATALOG_CACHE: dict[str, Any] = {}


def root_path() -> pathlib.Path:
    root = config.get_static_assets_directory()
    if root is None:
        raise fastapi.HTTPException(503, "Static catalog directory is not configured")
    return root.resolve()


@contextlib.contextmanager
def database(module: str, name: str, *, base_only: bool = False):
    """Open an installed catalog read-only and translate broken files to 503."""
    lock = _UNIT_CATALOG_LOCK if module == "units" and not base_only else contextlib.nullcontext()
    with lock:
        try:
            if module == "units" and not base_only:
                root = _staged_unit_directory()
                path = root / name
            else:
                root = (
                    config.get_base_assets_directory()
                    if base_only or module == "events"
                    else config.get_active_module_directory(module)
                )
                if root is None:
                    raise OSError("Catalog directory is unavailable")
                path = root.resolve() / module / name if base_only or module == "events" else root.resolve() / name
            if path.is_symlink() or not path.is_file() or path.resolve() != path.absolute():
                raise OSError("Catalog is missing or is a symlink")
            with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                yield connection
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
            raise fastapi.HTTPException(503, f"Cannot read installed {module} catalog") from error


def _staged_unit_directory() -> pathlib.Path:
    """Build an isolated admin catalog using the same compiler as Global Apply."""
    from ..static_assets import compile_units

    base = config.get_base_assets_directory()
    if base is None:
        raise OSError("Base unit catalog is unavailable")
    base = base.resolve()
    store = overlay_store.OverlayStore(base_dir=base)
    with store.preview_sources() as (revision, entries, read_blob):
        units = [entry for entry in entries if entry["domain"] == "units"]
        base_stat = (base / "units/unit_catalog.sqlite").stat()
        try:
            database_stat = store.db_path.stat()
            database_identity = (database_stat.st_dev, database_stat.st_ino)
        except FileNotFoundError:
            database_identity = None
        key = (
            base,
            base_stat.st_ino,
            base_stat.st_mtime_ns,
            base_stat.st_size,
            store.db_path,
            database_identity,
            revision,
        )
        if _UNIT_CATALOG_CACHE.get("key") == key:
            return _UNIT_CATALOG_CACHE["directory"]
        temporary = None
        directory = base / "units"
        if units:
            compiled = config.get_compiled_assets_directory()
            if compiled.is_symlink():
                raise ValueError("Compiled directory must not be a symlink")
            compiled = compiled.resolve()
            compiled.mkdir(parents=True, exist_ok=True)
            temporary = tempfile.TemporaryDirectory(prefix=".admin-units-", dir=compiled)
            try:
                output = pathlib.Path(temporary.name) / "units"
                if compile_units.compile_units(base, output, units, read_blob, f"staged-{revision}") is not None:
                    directory = output
            except BaseException:
                temporary.cleanup()
                raise
        previous = _UNIT_CATALOG_CACHE.get("temporary")
        _UNIT_CATALOG_CACHE.update(key=key, directory=directory, temporary=temporary)
        if previous is not None:
            previous.cleanup()
        return directory


def normalize(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("’", "'").replace("‘", "'")
    text = re.sub(r"μ'?s|muse", "缪斯", text)
    for source, target in (("虹ヶ咲", "虹咲"), ("編", "篇"), ("後半", "后半"), ("水着", "泳装")):
        text = text.replace(source, target)
    return re.sub(r"\s+", "", text)


def unit_documents(connection: sqlite3.Connection) -> dict:
    return {
        row["name"]: json.loads(row["document_json"])
        for row in connection.execute("SELECT * FROM catalog_documents WHERE name NOT GLOB 'original_unit:*'")
    }


def pair_index(documents: dict) -> dict[int, list]:
    result: dict[int, list] = {}
    for views in documents.get("relationships", {}).get("duos", []):
        for view in views:
            for identity in view.get("ids", []):
                result[identity] = views
    return result


def album_groups(documents: dict) -> dict[str, str]:
    halves: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for identity, value in documents.get("series", {}).items():
        name, group = value[:2]
        base = re.sub(r"\s*(前半|後半)$", "", name).strip()
        if name != base:
            halves.setdefault((str(group), base), []).append((identity, name))
    result = {}
    for values in halves.values():
        if len(values) == 2 and all(any(name.endswith(part) for _, name in values) for part in ("前半", "後半")):
            result.update({identity: "s" + values[0][0] for identity, _ in values})
    return result


def direct_key(query: str):
    return re.fullmatch(
        r"(?:(unit_id|id|no\.?|#)\s*:?\s*)?(\d+)", unicodedata.normalize("NFKC", query.strip()), re.IGNORECASE
    )


def indexed_unit_query(filters: dict[str, list[str]], query: str) -> tuple[str, list]:
    """Narrow candidates through catalog indexes before applying derived facets."""
    columns = {
        "rarity": "rarity",
        "color": "color",
        "kind": "kind",
        "who": "unit_type_id",
        "sid": "skill_id",
        "lead": "leader_type",
    }
    clauses = []
    parameters = []
    for key, column in columns.items():
        values = filters.get(key, [])
        if values:
            clauses.append(f"{column} IN ({','.join('?' for _ in values)})")
            parameters.extend(values)
    direct = direct_key(query)
    if direct:
        column = "unit_id" if (direct[1] or "").lower() in ("unit_id", "id") else "unit_number"
        clauses.append(f"{column} = ?")
        parameters.append(int(direct[2]))
    return "SELECT * FROM units" + (" WHERE " + " AND ".join(clauses) if clauses else ""), parameters


def facet_values(card: dict, documents: dict) -> dict[str, list[str]]:
    levels = documents.get("skillLevels", {}).get(str(card.get("sid")), [])
    tags = {str(value) for value in card.get("tag", [])}
    for canonical, alternate in documents.get("relationships", {}).get("pair_aliases", {}).items():
        if canonical in tags or str(alternate) in tags:
            tags.update((canonical, str(alternate)))
    albums = {str(value) for value in card.get("album", [])}
    albums.update(documents.get("_album_groups", {}).get(identity, identity) for identity in albums.copy())
    return {
        "rarity": [str(card.get("rarity", ""))],
        "color": [str(card.get("color", ""))],
        "team": [str(card.get("team", ""))],
        "who": [str(card.get("who", ""))],
        "sub": [str(card.get("sub") or "无小队标签")],
        "subSource": [str(card.get("subSource", ""))],
        "year": [str(card.get("year") or "无年级")],
        "kind": [str(card.get("kind", ""))],
        "tag": sorted(tags) or ["0"],
        "album": sorted(albums) or ["0"],
        "bonus": [str(value[0]) for value in card.get("extra", [])] or ["0"],
        **{key: [str(card[key])] if card.get(key) is not None else [] for key in ("trigger", "effect", "lead")},
        **{key: [str(card[key])] if card.get(key) else [] for key in ("sid", "lid", "rate")},
        "threshold": [str(levels[0][0])] if card.get("trigger") and levels else [],
    }


def search_text(card: dict, row: sqlite3.Row, documents: dict) -> str:
    terms = [row["search_text"], card.get("rarity"), card.get("color"), card.get("year"), card.get("subSource")]
    identity, person = str(card["id"]), str(card.get("who"))
    for language in ("zh", "en"):
        translations = documents.get(language, {})
        terms.extend((translations.get("people", {}).get(person), translations.get("titles", {}).get(identity)))
        terms.extend(translations.get("series", {}).get(str(album)) for album in card.get("album", []))
    terms.extend(documents.get("series", {}).get(str(album), []) for album in card.get("album", []))
    centers = documents.get("centers", {})
    leader_key = f"{card.get('lead')}_{card.get('rate')}"
    for language in ("zh-CN", "ja", "en"):
        terms.append(centers.get(language, {}).get("name", {}).get(leader_key))
    return "|".join(normalize(term) for term in terms if term is not None)


def matches_query(card: dict, text: str, query: str, paired: bool) -> bool:
    direct = direct_key(query)
    if direct:
        key = "id" if (direct.group(1) or "").lower() in ("unit_id", "id") else "no"
        return card.get(key) == int(direct.group(2))
    for token in query.split():
        word = normalize(token)
        if word in ("pair", "合卡", "双人合卡", "ペア", "ペアカード"):
            if not paired:
                return False
        elif match := re.fullmatch(r"(技能|主唱|skill|leader):(\d+)", word):
            if card.get("sid" if match[1] in ("技能", "skill") else "lid") != int(match[2]):
                return False
        elif word not in text:
            return False
    return True


def preview_descriptors(card: dict, pairs: list, override: dict) -> dict:
    identity = card["id"]
    prefix = f"units/custom/{identity}/assets" if identity >= 1000001 else f"units/official/{identity}"
    roles = (
        ("main", "awakened")
        if identity >= 1000001
        else ("avatar_normal", "avatar_rank_max", "normal", "rank_max", "pair", "pair_rank_max")
    )
    result: dict[str, Any] = {
        role: "/api/v1/previews/" + urllib.parse.quote(f"{prefix}/{role}.png", safe="/") for role in roles
    }
    if identity >= 1000001:
        art = override.get("art", {})
        frames = override.get("frames", {})
        if "awakened" not in art:
            result["awakened"] = result["main"]
        for role in ("main", "awakened"):
            source = role if role in art else "main"
            result[f"{role}_rendered"] = (
                f"/api/v1/previews/{prefix}/{source}-crop.png"
                if frames.get(source, {}).get("mode") == "crop"
                else result[role]
            )
    result["pairs"] = [result["pair"], result["pair_rank_max"]] if pairs and "pair" in result else []
    return result


def list_units(
    query: str, filters: dict[str, list[str]], order: str, descending: bool, page: int, page_size: int
) -> dict:
    if direct_key(query):
        filters = {}
    with database("units", "unit_catalog.sqlite") as connection:
        documents = unit_documents(connection)
        pairs = pair_index(documents)
        documents["_album_groups"] = album_groups(documents)
        statement, parameters = indexed_unit_query(filters, query)
        records = []
        counts: dict[str, collections.Counter] = {key: collections.Counter() for key in FACETS}
        for row in connection.execute(statement, parameters):
            card = json.loads(row["card_json"])
            fields = facet_values(card, documents)
            if not all(set(values) & set(fields[key]) for key, values in filters.items() if values):
                continue
            views = pairs.get(card["id"], [])
            if query and not matches_query(card, search_text(card, row, documents), query, bool(views)):
                continue
            for key, values in fields.items():
                counts[key].update(set(values))
            override = json.loads(row["override_json"]) if row["is_custom"] else {}
            records.append((card, views, override))

    def rarity(card: dict) -> int:
        return (
            ["N", "R", "SR", "SSR", "UR"].index(card["rarity"])
            if card.get("rarity") in ("N", "R", "SR", "SSR", "UR")
            else -1
        )

    def sort_value(entry: tuple[dict, list, dict]):
        card = entry[0]
        values = {
            "number": card.get("no", 0),
            "id": card.get("id", 0),
            "rarity": rarity(card),
            "color": (
                ["Smile", "Pure", "Cool", "All"].index(card["color"])
                if card.get("color") in ("Smile", "Pure", "Cool", "All")
                else -1
            ),
            "role": card.get("who", 0),
        }
        if order.startswith("stat:"):
            _, rank, attribute = order.split(":")
            stats = card.get("stats", [])
            index = {"hp": 1, "smile": 2, "pure": 3, "cool": 4}[attribute]
            values[order] = stats[int(rank)][index] if len(stats) > int(rank) else None
        return values[order]

    records.sort(key=lambda entry: (rarity(entry[0]), entry[0].get("no", 0), entry[0]["id"]))
    present = [entry for entry in records if sort_value(entry) is not None]
    missing = [entry for entry in records if sort_value(entry) is None]
    present.sort(key=sort_value, reverse=descending)
    records = present + missing
    start = (page - 1) * page_size
    return {
        "items": [
            card | {"previews": preview_descriptors(card, views, override), "paired": bool(views)}
            for card, views, override in records[start : start + page_size]
        ],
        "total": len(records),
        "page": page,
        "page_size": page_size,
        "facets": {key: dict(sorted(value.items())) for key, value in counts.items()},
    }


def local_member_records(custom: bool) -> dict:
    """Return staged editor records without consulting the active generation."""
    kind = "custom" if custom else "override"
    return {
        entry["entry_key"]: entry["payload"].get("document", entry["payload"])
        for entry in overlay_store.OverlayStore().list_entries("units", kind)
    }


def _unit_detail(connection: sqlite3.Connection, identity: int) -> dict:
    row = connection.execute("SELECT * FROM units WHERE unit_id = ?", (identity,)).fetchone()
    if row is None:
        raise fastapi.HTTPException(404, "Unit not found")
    documents = unit_documents(connection)
    card = json.loads(row["card_json"])
    views = pair_index(documents).get(identity, [])
    native = json.loads(row["native_json"])
    override = json.loads(row["override_json"])
    if override and not row["is_custom"]:
        override = {"unitId": identity, "changes": {}} | override
    unchanged = not row["is_custom"] and not any(override.get(key) for key in ("changes", "growth", "skillTemplate"))
    original = {"card": card, "native": native} if unchanged else None
    if not row["is_custom"] and not unchanged:
        source = connection.execute(
            "SELECT document_json FROM catalog_documents WHERE name = ?", (f"original_unit:{identity}",)
        ).fetchone()
        if source is not None:
            original = json.loads(source["document_json"])
    return {
        "card": card,
        "native": native,
        "original": original,
        "override": override,
        "growth": documents.get("growth", {}).get(str(card.get("pattern"))),
        "unit_level_limit_id": row["unit_level_limit_id"],
        "limit_growth": documents.get("limitGrowth", {}),
        "skill_levels": documents.get("skillLevels", {}).get(str(card.get("sid"))),
        "centers": documents.get("centers", {}),
        "pairs": views,
        "previews": preview_descriptors(card, views, override),
        "translations": {name: documents.get(name, {}) for name in ("zh", "en")},
    }


def unit_detail(identity: int) -> dict:
    with database("units", "unit_catalog.sqlite") as connection:
        detail = _unit_detail(connection, identity)
    kind = "custom" if identity >= 1000001 else "override"
    entry = overlay_store.OverlayStore().get_entry("units", kind, str(identity))
    if entry is not None:
        detail["override"] = entry["payload"].get("document", entry["payload"])
    return detail


def _original_member_rules(connection: sqlite3.Connection) -> dict:
    """Recover official peer identities overwritten by catalog compilation."""
    source = connection.execute("SELECT document_json FROM catalog_documents WHERE name = 'editor-rules'").fetchone()
    if source is None:
        raise fastapi.HTTPException(503, "Installed member editor rules are unavailable")
    rules = json.loads(source["document_json"])
    rows = connection.execute(
        "SELECT units.unit_id, units.is_custom, units.override_json, originals.document_json AS original_json "
        "FROM units LEFT JOIN catalog_documents AS originals "
        "ON originals.name = 'original_unit:' || units.unit_id"
    )
    for row in rows:
        identity = str(row["unit_id"])
        if row["is_custom"]:
            rules["units"].pop(identity, None)
            continue
        override = json.loads(row["override_json"])
        if any(override.get(key) for key in ("changes", "growth", "skillTemplate")):
            if row["original_json"] is None:
                raise fastapi.HTTPException(503, "Original member rules are unavailable in the installed catalog")
            card = json.loads(row["original_json"])["card"]
            if card["id"] != row["unit_id"]:
                raise ValueError("Original member ID does not match the installed catalog")
            rules["units"][identity][:3] = [card["sid"] or 0, card["rarity"], card["kind"]]
    return rules


def member_editor_snapshot(identity: int) -> tuple[dict, dict]:
    """Read the unmodified member and original peer rules from the base catalog."""
    with database("units", "unit_catalog.sqlite", base_only=True) as connection:
        return _unit_detail(connection, identity), _original_member_rules(connection)


def event_summaries() -> dict:
    with database("events", "event_catalog.sqlite") as connection:
        summaries = []
        for row in connection.execute("SELECT * FROM events ORDER BY start_at DESC, event_id"):
            summary = json.loads(row["summary_json"])
            summary.update(
                {
                    "id": row["event_id"],
                    "state": row["state"],
                    "published_event_id": row["published_event_id"],
                    "published_revision": row["published_revision"],
                    "published_saved_revision": row["published_saved_revision"],
                    "previews": {
                        role: f"/api/v1/previews/events/definitions/{row['event_id']}/assets/{role}.png"
                        for role in ("banner", "background")
                    },
                }
            )
            summaries.append(summary)
        templates = {
            row["template_id"]: json.loads(row["summary_json"])
            for row in connection.execute(
                "SELECT template_id, json_remove(template_json, '$.rows') AS summary_json FROM templates"
            )
        }
        presets = {row["kind"]: json.loads(row["preset_json"]) for row in connection.execute("SELECT * FROM presets")}
        references = {
            row["reference_id"]: json.loads(row["reference_json"])
            for row in connection.execute("SELECT * FROM reward_references")
        }
    from . import event_release, events

    if any(kind not in presets for kind in event_release.KINDS) or "prizes" not in references:
        raise fastapi.HTTPException(503, "Base event presets or reward references are unavailable")
    store = overlay_store.OverlayStore()
    by_id = {summary["id"]: summary for summary in summaries}
    publications = {
        entry["entry_key"]: entry["payload"].get("document", entry["payload"])
        for entry in store.list_entries("events", "publication")
    }
    for entry in store.list_entries("events"):
        identity, payload = entry["entry_key"], entry["payload"]
        document = payload.get("document", payload)
        if entry["kind"] == "template":
            templates[identity] = {key: value for key, value in document.items() if key != "rows"}
        elif entry["kind"] in ("event", "definition", "custom"):
            event = _staged_event(identity, document)
            publication = publications.get(identity, document.get("publication") or {})
            summary = json.loads(events.definition_files(identity, event)[f"events/definitions/{identity}/event.json"])
            summary.update(
                id=identity,
                state=publication.get("state", "unpublished"),
                published_event_id=publication.get("event_id"),
                published_revision=publication.get("revision"),
                published_saved_revision=publication.get("saved_revision"),
                previews={
                    role: f"/api/v1/previews/events/definitions/{identity}/assets/{role}.png"
                    for role in ("banner", "background")
                },
            )
            by_id[identity] = summary
    ordered = sorted(by_id.values(), key=lambda item: item.get("schedule", {}).get("start_at", ""), reverse=True)
    return {"events": ordered, "templates": templates, "presets": presets, "reward_references": references}


def _staged_event(identity: str, document: dict):
    from . import events

    fields = {key: value for key, value in document.items() if key in events.Event.model_fields}
    fields.update(art=events.assets(identity), revision=document.get("revision", 1), preset=document.get("preset"))
    try:
        return events.StoredEvent.model_validate(fields)
    except ValueError as error:
        raise fastapi.HTTPException(503, "Invalid staged event definition") from error


def event_template_detail(identity: str, builtin_only: bool = False) -> dict | None:
    if not builtin_only:
        entry = overlay_store.OverlayStore().get_entry("events", "template", identity)
        if entry is not None:
            return entry["payload"].get("document", entry["payload"])
    with database("events", "event_catalog.sqlite") as connection:
        query = (
            "SELECT builtin_json AS template_json FROM templates WHERE template_id = ?"
            if builtin_only
            else "SELECT template_json FROM templates WHERE template_id = ?"
        )
        row = connection.execute(query, (identity,)).fetchone()
        return json.loads(row["template_json"]) if row is not None and row["template_json"] is not None else None


def event_detail(identity: str) -> dict:
    store = overlay_store.OverlayStore()
    for kind in ("event", "definition", "custom"):
        entry = store.get_entry("events", kind, identity)
        if entry is not None:
            return _staged_event(identity, entry["payload"].get("document", entry["payload"])).model_dump(
                exclude_none=True
            )
    with database("events", "event_catalog.sqlite") as connection:
        row = connection.execute("SELECT * FROM event_details WHERE event_id = ?", (identity,)).fetchone()
        if row is None:
            raise fastapi.HTTPException(404, "Event not found")
        event = json.loads(row["event_json"])
        schedule = event.pop("schedule")
        event["times"] = [
            datetime.datetime.fromisoformat(schedule[key])
            .astimezone(datetime.timezone(datetime.timedelta(hours=8)))
            .strftime("%Y-%m-%dT%H:%M")
            for key in ("start_at", "end_at", "settle_until", "close_at")
        ]
        event.update(
            songs=json.loads(row["songs_json"]),
            rows=json.loads(row["rewards_json"]),
            rules=json.loads(row["rules_json"]),
            preset=json.loads(row["preset_json"]),
        )
        return event

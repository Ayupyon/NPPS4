"""Read item masters, derive editor metadata, and inspect deletion references."""

import copy
import functools
import pathlib
import sqlite3
import urllib.parse

import fastapi

from . import item_validation, song_store
from ..config import config
from ..data import schema
from ..static_assets import overlay_store
from ..system import item_catalog

from typing import Any

Json = item_validation.Json
BASELINE = pathlib.Path(config.ROOT_DIR) / "data/db/59.4/item.db_"
SUBTYPE_LABELS = {
    "currency": "Core currency",
    "scouting_ticket": "Scouting ticket",
    "general": "General item",
    "recovery_percentage": "LP recovery (%)",
    "recovery_fixed": "LP recovery (fixed)",
    "buff": "Buff item",
    "unit_reinforce": "Unit reinforcement",
    "unit_enhance": "Unit enhancement",
    "change_delegate": "Partner change",
    "user_rank_up": "Rank up",
    "lottery_ticket": "Lottery ticket",
    "item_exchange": "Item exchange",
}


def reconstruct(database: sqlite3.Connection, kind: item_validation.Kind, identity: int) -> Json:
    table, key, add_type = item_validation.TABLES[kind]
    found = song_store.rows(database, f'SELECT * FROM "{table}" WHERE "{key}" = ?', (identity,))
    if not found:
        raise fastapi.HTTPException(404, "Item not found")
    document = {"origin": "official", "archived": False, "item": found[0], "asset_overrides": {}}
    if kind == "general":
        for field, table in item_validation.SUBTABLES.items():
            values = song_store.rows(database, f'SELECT * FROM "{table}" WHERE item_id = ? ORDER BY rowid', (identity,))
            if values:
                document[field] = values if field == "unit_reinforce_target_units" else values[0]
    values = song_store.rows(
        database, "SELECT * FROM item_expire_m WHERE add_type = ? AND item_id = ?", (add_type, identity)
    )
    if values:
        document["expire"] = values[0]
    return document


@functools.lru_cache(maxsize=4)
def _baseline_documents(path: pathlib.Path, modified_ns: int, size: int) -> dict[str, dict[int, Json]]:
    """Load an immutable baseline snapshot once per file generation."""
    result: dict[str, dict[int, Json]] = {}
    with song_store.read_database(path) as database:
        kinds: tuple[item_validation.Kind, ...] = ("general", "recovery")
        for kind in kinds:
            table, key, _ = item_validation.TABLES[kind]
            result[kind] = {
                row[0]: reconstruct(database, kind, row[0])
                for row in database.execute(f'SELECT "{key}" FROM "{table}"').fetchall()
            }
    return result


def baseline(kind: item_validation.Kind, identity: int) -> Json:
    try:
        root = config.get_base_assets_directory()
        path = (root / "items/item.db_" if root is not None else BASELINE).resolve(strict=True)
        stat = path.stat()
    except OSError as error:
        raise fastapi.HTTPException(503, "Could not read the 59.4 item baseline") from error
    document = _baseline_documents(path, stat.st_mtime_ns, stat.st_size)[kind].get(identity)
    if document is None:
        raise fastapi.HTTPException(404, "Official baseline item not found")
    return copy.deepcopy(document)


def local_documents(kind: item_validation.Kind) -> list[Json]:
    root = config.get_base_assets_directory()
    path = root / "items/item.db_" if root is not None else BASELINE
    try:
        path = path.resolve(strict=True)
        stat = path.stat()
        documents = copy.deepcopy(_baseline_documents(path, stat.st_mtime_ns, stat.st_size)[kind])
    except OSError as error:
        raise fastapi.HTTPException(503, "Could not read the 59.4 item baseline") from error
    for entry in overlay_store.OverlayStore().list_entries("items", kind):
        documents[int(entry["entry_key"])] = copy.deepcopy(entry["payload"].get("document", entry["payload"]))
    return [value for _, value in sorted(documents.items())]


def local_document(kind: item_validation.Kind, identity: int) -> Json:
    for document in local_documents(kind):
        if document["item"][item_validation.TABLES[kind][1]] == identity:
            return document
    raise fastapi.HTTPException(404, "Item not found")


def overridden(kind: item_validation.Kind, document: Json) -> bool:
    if document["origin"] != "official":
        return False
    identity = document["item"][item_validation.TABLES[kind][1]]
    original = baseline(kind, identity)
    return item_validation.ItemDocument.model_validate(document) != item_validation.ItemDocument.model_validate(
        original
    )


def preview_urls(document: Json) -> dict[str, str]:
    return {
        field: "/api/v1/items/assets/" + urllib.parse.quote(path.removeprefix("external/"), safe="/")
        for field in item_validation.ICON_FIELDS
        if (path := document["item"].get(field))
    }


def describe(kind: item_validation.Kind, document: Json, scouting_ids: set[int] | None = None) -> Json:
    """Derive UI classification from item capabilities and actual server support."""
    item = document["item"]
    identity = item[item_validation.TABLES[kind][1]]
    protected = kind == "general" and identity in item_validation.PROTECTED_IDS
    effect = ""
    if kind == "recovery":
        subtype = "recovery_percentage" if item["recovery_type"] == 1 else "recovery_fixed"
        effect = f"LP +{item['recovery_value']}" + ("%" if item["recovery_type"] == 1 else "")
    elif protected:
        subtype = "currency"
    else:
        subtype = next((name for name in SUBTYPE_LABELS if document.get(name)), "general")
        if subtype == "general" and identity in (scouting_ids if scouting_ids is not None else scouting_item_ids()):
            subtype = "scouting_ticket"
        if item.get("effect_value") is not None:
            effect = str(item["effect_value"])
    usable = kind == "recovery" or protected or subtype == "scouting_ticket"
    previews = preview_urls(document)
    return {
        "kind": kind,
        "item_id": identity,
        "origin": document["origin"],
        "archived": document["archived"],
        "protected": protected,
        **{name: item.get(name) for name in ("name", "name_en", "description", "description_en")},
        "subtype": subtype,
        "subtype_label": SUBTYPE_LABELS[subtype],
        "effect_summary": effect,
        "in_game_usable": usable,
        "usage_note": (
            "Supported by the current game server" if usable else "Static data only; no game handler is implemented"
        ),
        "icon_url": next(iter(previews.values()), None),
        "has_custom_assets": bool(document["asset_overrides"]),
        "overridden": overridden(kind, document),
    }


def server_data() -> Json:
    """Read static configuration or fail closed when references cannot be checked."""
    try:
        path = pathlib.Path(config.get_server_data_path())
        value = schema.SerializedServerData.model_validate_json(path.read_bytes())
        return value.model_dump(mode="json", by_alias=True)
    except (OSError, TypeError, ValueError) as error:
        raise fastapi.HTTPException(503, "Could not verify server configuration references") from error


def scouting_item_ids() -> set[int]:
    value = server_data()
    found: set[int] = {1}

    def scan(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("cost_type") == 1000 and type(node.get("cost_item_id")) is int:
                found.add(node["cost_item_id"])
            for child in node.values():
                scan(child)
        elif isinstance(node, list):
            for child in node:
                scan(child)

    scan(value.get("secretbox_data", []))
    return found


def json_references(value: Any, kind: item_validation.Kind, identity: int, source: str) -> list[str]:
    """Scan typed rewards and scouting costs while keeping their JSON locations."""
    add_type = item_validation.TABLES[kind][2]
    found: list[str] = []

    def scan(node: Any, location: str) -> None:
        if isinstance(node, dict):
            if (node.get("item_id") == identity and node.get("add_type") == add_type) or (
                kind == "general" and node.get("cost_type") == 1000 and node.get("cost_item_id") == identity
            ):
                found.append(location)
            for key, child in node.items():
                scan(child, f"{location}/{key}")
        elif isinstance(node, list):
            for index, child in enumerate(node):
                scan(child, f"{location}/{index}")

    scan(value, source)
    return found


def references(kind: item_validation.Kind, identity: int, main_path: pathlib.Path | None) -> Json:
    table = "item" if kind == "general" else "recovery_item"
    static = json_references(server_data(), kind, identity, "server_data.json")
    live = song_store.live_path()
    if not live.is_file():
        raise fastapi.HTTPException(503, "Cannot verify song reward references without a live master")
    with song_store.read_database(live) as database:
        static.extend(
            f"songs/live_goal_reward_m/{row[0]}"
            for row in database.execute(
                "SELECT live_goal_reward_id FROM live_goal_reward_m WHERE add_type = ? AND item_id = ?",
                (item_validation.TABLES[kind][2], identity),
            )
        )
    # Exchanges between general items also retain a static reference.
    if kind == "general":
        base = config.get_base_assets_directory()
        item_database = base / "items/item.db_" if base is not None else item_catalog.get_item_db_path() or BASELINE
        with song_store.read_database(item_database) as database:
            static.extend(
                f"items/general/{row[0]}/item_exchange"
                for row in database.execute(
                    "SELECT item_id FROM item_exchange_m WHERE next_item_id = ? AND item_id != ?", (identity, identity)
                )
            )
    with song_store.read_database(main_path) as database:
        ownership = database.execute(
            f'SELECT COUNT(DISTINCT user_id), COALESCE(SUM(amount), 0) FROM "{table}" WHERE item_id = ? AND amount > 0',
            (identity,),
        ).fetchone()
    return {"owner_count": ownership[0], "total_amount": ownership[1], "static_references": sorted(set(static))}

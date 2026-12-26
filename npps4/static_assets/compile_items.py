"""Compile item overlays over a cloned installed 59.4 item database."""

import collections.abc
import contextlib
import copy
import datetime
import hashlib
import json
import pathlib
import sqlite3

from . import compiler_support, png_validation
from ..admin_api import item_validation
from ..system import item_catalog

from typing import Any


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]


def _insert_row(connection: sqlite3.Connection, table: str, row: dict[str, Any]) -> dict[str, Any]:
    columns = _columns(connection, table)
    if not isinstance(row, dict) or set(row) - set(columns):
        raise ValueError(f"Unexpected columns in {table}")
    complete = {name: row.get(name) for name in columns}
    placeholders = ",".join("?" for _ in columns)
    quoted = ",".join(f'"{column}"' for column in columns)
    connection.execute(f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders})', tuple(complete.values()))
    return complete


def _replace_owned_rows(connection: sqlite3.Connection, kind: str, identity: int, document: dict[str, Any]) -> None:
    if kind == "general":
        for field, table in item_validation.SUBTABLES.items():
            connection.execute(f'DELETE FROM "{table}" WHERE item_id=?', (identity,))
            values = document.get(field)
            if values is None:
                continue
            rows = values if field == "unit_reinforce_target_units" else [values]
            if not isinstance(rows, list):
                raise ValueError(f"Invalid {field} rows")
            for row in rows:
                if not isinstance(row, dict) or row.get("item_id") != identity:
                    raise ValueError(f"{field} ownership mismatch")
                _insert_row(connection, table, row)
        if document.get("unit_reinforce_target_units") and not document.get("unit_reinforce"):
            raise ValueError("Reinforcement targets require an owning reinforcement row")
    add_type = item_validation.TABLES[kind][2]
    connection.execute("DELETE FROM item_expire_m WHERE add_type=? AND item_id=?", (add_type, identity))
    expire = document.get("expire")
    if expire:
        if expire.get("item_id") != identity or expire.get("add_type") != add_type:
            raise ValueError("Item expiry ownership mismatch")
        _insert_row(connection, "item_expire_m", expire)


def _assets_for_document(
    document: dict[str, Any],
    sources: dict[str, Any],
    references: set[str],
    read_blob: collections.abc.Callable[[str], bytes | None],
    assets: dict[str, bytes],
) -> None:
    icons = {
        value.removeprefix("external/")
        for name, value in document["item"].items()
        if name in item_validation.ICON_FIELDS and isinstance(value, str)
    }
    overrides = document.get("asset_overrides", {})
    if not isinstance(overrides, dict):
        raise ValueError("Item asset_overrides must be an object")
    for virtual, value in sorted(overrides.items()):
        compiler_support.relative_path(virtual)
        if (
            virtual not in icons
            or not virtual.startswith(("assets/image/", "en/assets/image/"))
            or not virtual.endswith(".png")
        ):
            raise ValueError(f"Invalid item asset override: {virtual}")
        digest = compiler_support.blob_digest(value, sources, references)
        content = compiler_support.verified_blob(digest, read_blob)
        png_validation.validate_png(content)
        previous = assets.get(virtual)
        if previous is not None and previous != content:
            raise ValueError(f"Conflicting item asset override: {virtual}")
        assets[virtual] = content
        overrides[virtual] = f"{digest}.png"


def _replace_item(
    connection: sqlite3.Connection,
    kind: str,
    identity: int,
    document: dict[str, Any],
    documents: dict[str, dict[str, Any]],
) -> None:
    table, key, _ = item_validation.TABLES[kind]
    previous = documents[kind].get(str(identity))
    origin, archived = document.get("origin"), document.get("archived")
    if origin not in ("official", "custom") or type(archived) is not bool:
        raise ValueError("Invalid item origin or archived flag")
    if origin == "custom" and not 1000001 <= identity < 2**63:
        raise ValueError("Custom item ID must be at least 1000001")
    if previous is None and origin != "custom" or previous is not None and previous["origin"] != origin:
        raise ValueError("Item origin does not match the installed catalog")
    row = document.get("item")
    if not isinstance(row, dict) or row.get(key) != identity:
        raise ValueError("Item identity mismatch")
    if kind == "general" and identity in item_validation.PROTECTED_IDS:
        if origin != "official" or archived or row.get("item_category_id") != identity:
            raise ValueError(f"Invalid protected currency {identity}")
    if kind == "recovery" and (
        row.get("recovery_type") not in (1, 2)
        or type(row.get("recovery_value")) is not int
        or row["recovery_value"] <= 0
    ):
        raise ValueError("Invalid recovery item")
    connection.execute(f'DELETE FROM "{table}" WHERE "{key}"=?', (identity,))
    document["item"] = _insert_row(connection, table, row)
    _replace_owned_rows(connection, kind, identity, document)
    documents[kind][str(identity)] = document


def compile_items(
    base_dir: pathlib.Path,
    output_dir: pathlib.Path,
    entries: list[dict[str, Any]],
    read_blob: collections.abc.Callable[[str], bytes | None],
    generation: str,
) -> pathlib.Path:
    """Clone and validate the full item master, overlays and client update packages."""
    source = pathlib.Path(base_dir) / "items"
    output = pathlib.Path(output_dir)
    output.mkdir(parents=True, exist_ok=False)
    database = output / "item.db_"
    compiler_support.clone_database(compiler_support.source_file(source, "item.db_"), database)
    metadata = json.loads(compiler_support.source_file(source, "catalog_meta.json").read_bytes())
    documents = metadata["documents"]
    assets: dict[str, bytes] = {}
    baseline_assets = json.loads(compiler_support.source_file(source, "assets_manifest.json").read_bytes())["assets"]
    for virtual, record in baseline_assets.items():
        assets[virtual] = compiler_support.source_file(source, record["path"]).read_bytes()
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        for entry in sorted(
            entries, key=lambda item: (item["kind"], compiler_support.parse_entry_id(item["entry_key"]))
        ):
            kind, identity = entry["kind"], compiler_support.parse_entry_id(entry["entry_key"])
            if entry["domain"] != "items" or kind not in item_validation.TABLES or identity <= 0:
                raise ValueError("Invalid item overlay identity or kind")
            source_document, sources, references = compiler_support.entry_document(entry)
            raw = copy.deepcopy(source_document)
            for field in ("assets", "blobs", "asset_blobs"):
                raw.pop(field, None)
            model = item_validation.ItemDocument.model_validate(raw)
            expected_type = item_validation.GeneralItem if kind == "general" else item_validation.RecoveryItem
            if not isinstance(model.item, expected_type):
                raise ValueError("Item document does not match its kind")
            document = model.model_dump(by_alias=True, exclude_none=True)
            document["item"] = model.item.model_dump(by_alias=True)
            document.setdefault("asset_overrides", {})
            for name in (*item_validation.SUBTABLES, "expire"):
                value = getattr(model, name)
                if value:
                    if name in item_validation.SUBTABLES and kind != "general":
                        raise ValueError("Recovery items cannot own general sub-tables")
                    document[name] = (
                        [row.model_dump() for row in value] if isinstance(value, list) else value.model_dump()
                    )
                else:
                    document.pop(name, None)
            _assets_for_document(document, sources, references, read_blob, assets)
            _replace_item(connection, kind, identity, document, documents)
        invalid = connection.execute(
            "SELECT next_item_id FROM item_exchange_m WHERE amount <= 0 OR next_item_id NOT IN (SELECT item_id FROM kg_item_m) LIMIT 1"
        ).fetchone()
        if invalid:
            raise ValueError("Invalid item exchange target or amount")
    manifest: dict[str, dict[str, Any]] = {}
    referenced = {
        virtual
        for group in documents.values()
        for document in group.values()
        for virtual in document.get("asset_overrides", {})
    }
    for virtual in sorted(referenced):
        if virtual not in assets:
            raise ValueError(f"Missing item asset: {virtual}")
        content = assets[virtual]
        digest = hashlib.sha256(content).hexdigest()
        path = output / "assets" / f"{digest}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        manifest[virtual] = {
            "path": f"assets/{digest}.png",
            "size": len(content),
            "md5": hashlib.md5(content).hexdigest(),
            "sha256": digest,
        }
    compiler_support.write_json(output / "assets_manifest.json", {"assets": manifest})
    metadata.update(
        revision=generation,
        built_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        db_sha256=compiler_support.digest_file(database),
    )
    compiler_support.write_json(output / "catalog_meta.json", metadata)
    digest = compiler_support.digest_file(database)
    package = output / "client/update" / f"item_db_{digest[:8]}.zip"
    compiler_support.write_zip(package, {"db/item/item.db_": database})
    if manifest:
        asset_digest = hashlib.sha256(compiler_support.json_bytes(manifest)).hexdigest()[:8]
        compiler_support.write_zip(
            output / "client/update" / f"item_assets_{asset_digest}.zip",
            {virtual: assets[virtual] for virtual in manifest},
        )
    item_catalog._validate_item_files(database, output / "catalog_meta.json", package, digest)
    return output

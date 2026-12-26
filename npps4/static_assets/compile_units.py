"""Compile native unit overlays while preserving the installed SQLite schemas."""

import collections.abc
import contextlib
import copy
import datetime
import hashlib
import json
import pathlib
import sqlite3
import struct
import types

from . import compiler_support, native_unit_overrides, png_validation, unit_catalog_builder
from ..admin_api import custom_members, members
from ..system import item_catalog, unit_catalog

from typing import Any


def _encoded(value: Any) -> str:
    return compiler_support.json_bytes(value).decode().rstrip("\n")


def _documents(index: sqlite3.Connection) -> dict[str, Any]:
    return {
        name: json.loads(content)
        for name, content in index.execute("SELECT name, document_json FROM catalog_documents")
    }


def _unit(index: sqlite3.Connection, identity: int) -> dict[str, Any]:
    row = index.execute("SELECT * FROM units WHERE unit_id=?", (identity,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown unit {identity}")
    return dict(row)


def _check_image(content: bytes, *, crop_source: bool = False) -> None:
    png_validation.validate_png(content, crop_source=crop_source)
    if not crop_source and content[16:24] != struct.pack(">II", 512, 720):
        raise ValueError("Custom unit client artwork must be 512 x 720")


def _add_asset(assets: dict[str, bytes], path: str, content: bytes) -> None:
    compiler_support.relative_path(path)
    if not path.startswith(("assets/image/", "en/assets/image/")) or not path.endswith(".png"):
        raise ValueError(f"Invalid unit asset path: {path}")
    if path in assets and assets[path] != content:
        raise ValueError(f"Conflicting unit asset override: {path}")
    assets[path] = content


def _override_assets(
    document: dict[str, Any],
    sources: dict[str, Any],
    references: set[str],
    read_blob: collections.abc.Callable[[str], bytes | None],
    assets: dict[str, bytes],
) -> None:
    overrides = document.get("asset_overrides") or {}
    if not isinstance(overrides, dict):
        raise ValueError("Invalid unit asset overrides")
    for virtual, value in sorted(overrides.items()):
        digest = compiler_support.blob_digest(value, sources, references)
        content = compiler_support.verified_blob(digest, read_blob)
        png_validation.validate_png(content)
        _add_asset(assets, virtual, content)
        overrides[virtual] = f"{digest}.png"


def _custom_assets(
    identity: int,
    record: dict[str, Any],
    sources: dict[str, Any],
    references: set[str],
    read_blob: collections.abc.Callable[[str], bytes | None],
    assets: dict[str, bytes],
) -> None:
    for slot, value in sorted(record["art"].items()):
        digest = compiler_support.blob_digest(value, sources, references)
        content = compiler_support.verified_blob(digest, read_blob)
        frame = record.get("frames", {}).get(slot, {})
        is_crop = frame.get("mode") == "crop"
        _check_image(content, crop_source=is_crop)
        if is_crop:
            digest = compiler_support.blob_digest(frame.get("rendered"), sources, references)
            content = compiler_support.verified_blob(digest, read_blob)
            _check_image(content)
        _add_asset(assets, native_unit_overrides.custom_asset_path(identity, slot), content)


def _set_curve(index: sqlite3.Connection, identity: int, curve: int | None) -> None:
    index.execute("DELETE FROM unit_limit_curves WHERE unit_id=?", (identity,))
    index.execute("UPDATE units SET unit_level_limit_id=? WHERE unit_id=?", (curve, identity))
    if curve is not None:
        index.execute("INSERT INTO unit_limit_curves VALUES (?, ?)", (identity, curve))


def _refresh_index_row(
    native: sqlite3.Connection,
    index: sqlite3.Connection,
    documents: dict[str, Any],
    identity: int,
    record: dict[str, Any],
    curve: int | None,
    *,
    custom: bool,
    source_card: dict[str, Any],
    source_native: dict[str, Any],
) -> None:
    unit = dict(native.execute("SELECT * FROM unit_m WHERE unit_id=?", (identity,)).fetchone())
    card = unit_catalog_builder.effective_card(native, source_card, unit, record, curve, custom=custom)
    if custom or any(record.get(key) for key in ("changes", "growth", "skillTemplate")):
        if not custom:
            documents[f"original_unit:{identity}"] = {"card": source_card, "native": source_native}
        unit_catalog_builder.add_editor_tables(native, documents, card, source_card, record, curve, custom=custom)
    aliases = types.SimpleNamespace(aliases=documents.get("aliases", {}))
    search = unit_catalog_builder.search_text(card, aliases, documents)
    values = (
        identity,
        card["no"],
        card["rarity"],
        card["color"],
        card["kind"],
        card["who"],
        card["name"],
        card["title"],
        card["sid"],
        card["lead"],
        int(custom),
        curve,
        search,
        _encoded(card),
        _encoded(record),
        _encoded(unit),
    )
    index.execute("INSERT OR REPLACE INTO units VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
    for table, field in (("unit_tags", "tag"), ("unit_albums", "album")):
        index.execute(f'DELETE FROM "{table}" WHERE unit_id=?', (identity,))
        index.executemany(f'INSERT INTO "{table}" VALUES (?,?)', [(identity, value) for value in card.get(field, [])])
    _set_curve(index, identity, curve)


def _gameplay_or_assets(entry: dict[str, Any]) -> bool:
    document, _, _ = compiler_support.entry_document(entry)
    return entry["kind"] == "custom" or any(
        document.get(key) for key in ("changes", "growth", "skillTemplate", "asset_overrides")
    )


def _validate_admin_entries(base_dir: pathlib.Path, entries: list[dict[str, Any]]) -> None:
    if not entries:
        return
    catalog = compiler_support.source_file(pathlib.Path(base_dir) / "units", "unit_catalog.sqlite")
    with contextlib.closing(sqlite3.connect(catalog.resolve().as_uri() + "?mode=ro", uri=True)) as index:
        row = index.execute("SELECT document_json FROM catalog_documents WHERE name='editor-rules'").fetchone()
        if row is None:
            raise ValueError("Missing unit editor rules")
        rules = members.Rules.model_validate_json(row[0])
        for entry in entries:
            if entry["domain"] != "units" or entry["kind"] != "override":
                raise ValueError("Invalid admin-only unit overlay")
            identity = compiler_support.parse_entry_id(entry["entry_key"])
            if not index.execute("SELECT 1 FROM units WHERE unit_id=? AND is_custom=0", (identity,)).fetchone():
                raise ValueError(f"Unknown official unit {identity}")
            document, _, _ = compiler_support.entry_document(entry)
            record = {key: value for key, value in document.items() if key not in ("assets", "blobs", "asset_blobs")}
            record.setdefault("unitId", identity)
            record.setdefault("changes", {})
            if record["unitId"] != identity:
                raise ValueError("Unit overlay identity mismatch")
            members.check_record(members.Override.model_validate(record), rules)


def compile_units(
    base_dir: pathlib.Path,
    output_dir: pathlib.Path,
    entries: list[dict[str, Any]],
    read_blob: collections.abc.Callable[[str], bytes | None],
    generation: str,
) -> pathlib.Path | None:
    """Materialize client-changing unit edits, omitting a pure admin-only module."""
    if not any(_gameplay_or_assets(entry) for entry in entries):
        _validate_admin_entries(pathlib.Path(base_dir), entries)
        return None
    source = pathlib.Path(base_dir) / "units"
    output = pathlib.Path(output_dir)
    output.mkdir(parents=True, exist_ok=False)
    database, catalog = output / "unit.db_", output / "unit_catalog.sqlite"
    compiler_support.clone_database(compiler_support.source_file(source, "unit.db_"), database)
    compiler_support.clone_database(compiler_support.source_file(source, "unit_catalog.sqlite"), catalog)
    metadata = json.loads(compiler_support.source_file(source, "catalog_meta.json").read_bytes())
    assets: dict[str, bytes] = {}
    with contextlib.closing(sqlite3.connect(database)) as native, contextlib.closing(sqlite3.connect(catalog)) as index:
        native.row_factory = sqlite3.Row
        index.row_factory = sqlite3.Row
        documents = _documents(index)
        rules = members.Rules.model_validate_json(_encoded(documents["editor-rules"]))
        custom_rules = custom_members.CustomRules.model_validate_json(_encoded(documents["custom-rules"]))
        mappings = {
            identity: 1
            for (identity,) in native.execute(
                "SELECT u.unit_id FROM unit_m AS u JOIN unit_level_up_pattern_m AS p ON p.unit_level_up_pattern_id=u.unit_level_up_pattern_id WHERE u.rarity=4 GROUP BY u.unit_id HAVING COUNT(*)=100"
            )
        }
        index.execute("DELETE FROM unit_limit_curves")
        index.execute("UPDATE units SET unit_level_limit_id=NULL")
        for identity, curve in mappings.items():
            _set_curve(index, identity, curve)
        official = {row["unit_id"]: dict(row) for row in native.execute("SELECT * FROM unit_m")}
        baseline_cards = {
            row["unit_id"]: json.loads(row["card_json"])
            for row in index.execute("SELECT unit_id, card_json FROM units")
        }
        data = types.SimpleNamespace(official=official)
        used_cards = {
            value for unit in official.values() for value in (unit["normal_card_id"], unit["rank_max_card_id"])
        }
        next_card = 1000001
        custom_ids, overridden_ids = [], []
        ordered = sorted(
            entries, key=lambda entry: (compiler_support.parse_entry_id(entry["entry_key"]), entry["kind"])
        )
        for entry in ordered:
            identity = compiler_support.parse_entry_id(entry["entry_key"])
            if (
                entry["domain"] != "units"
                or entry["kind"] not in ("override", "custom")
                or not 0 < identity <= 2147483647
            ):
                raise ValueError("Invalid unit overlay identity or kind")
            document, sources, references = compiler_support.entry_document(entry)
            record = copy.deepcopy(document)
            for field in ("assets", "blobs", "asset_blobs"):
                record.pop(field, None)
            if entry["kind"] == "override":
                original = _unit(index, identity)
                if original["is_custom"]:
                    raise ValueError("Cannot override a custom unit as official")
                record.setdefault("unitId", identity)
                record.setdefault("changes", {})
                if record["unitId"] != identity:
                    raise ValueError("Unit overlay identity mismatch")
                validated = members.Override.model_validate(record)
                members.check_record(validated, rules)
                record = validated.model_dump(exclude_none=True)
                record.setdefault("changes", {})
                _override_assets(record, sources, references, read_blob, assets)
                unit = dict(official[identity])
                source_card = json.loads(original["card_json"])
                source_native = dict(unit)
                native_unit_overrides.apply_stats(native, unit, record["changes"])
                curve = native_unit_overrides.apply_growth(native, unit, record.get("growth"))
                native_unit_overrides.apply_skill(native, unit, record, record["changes"])
                native_unit_overrides.apply_leader(native, unit, record["changes"])
                overridden_ids.append(identity)
            else:
                if identity < 1000001 or identity in official:
                    raise ValueError("Invalid custom unit ID")
                validated = custom_members.Member.model_validate(record)
                custom_members.check(validated, rules, custom_rules)
                _custom_assets(identity, record, sources, references, read_blob, assets)
                while next_card in used_cards or next_card + 1 in used_cards:
                    next_card += 2
                if next_card + 1 > 2147483647:
                    raise ValueError("Custom card ID space exhausted")
                if record["baseId"] not in baseline_cards or record["baseId"] not in official:
                    raise ValueError(f"Unknown unit {record['baseId']}")
                source_card, source_native = baseline_cards[record["baseId"]], official[record["baseId"]]
                curve = native_unit_overrides.add_custom_unit(native, data, identity, record, next_card)
                used_cards.update((next_card, next_card + 1))
                next_card += 2
                custom_ids.append(identity)
            _refresh_index_row(
                native,
                index,
                documents,
                identity,
                record,
                curve,
                custom=entry["kind"] == "custom",
                source_card=source_card,
                source_native=source_native,
            )
        index.executemany(
            "INSERT OR REPLACE INTO catalog_documents VALUES (?,?)",
            [(name, _encoded(value)) for name, value in documents.items()],
        )
        mappings = {
            row[0]: row[1] for row in index.execute("SELECT unit_id, unit_level_limit_id FROM unit_limit_curves")
        }
        native.commit()
        index.commit()
    manifest = {}
    for virtual, content in sorted(assets.items()):
        digest = hashlib.sha256(content).hexdigest()
        target = output / "assets" / f"{digest}.png"
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(content)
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
        native_db_sha256=compiler_support.digest_file(database),
        catalog_db_sha256=compiler_support.digest_file(catalog),
        unit_level_limit_ids={str(identity): curve for identity, curve in mappings.items()},
        custom_unit_ids=custom_ids,
        overridden_unit_ids=overridden_ids,
    )
    metadata["unit_count"] = len(official) + len(custom_ids)
    metadata["unit_level_limit_curves"] = len(set(mappings.values()))
    compiler_support.write_json(output / "catalog_meta.json", metadata)
    cards = []
    if custom_ids:
        with contextlib.closing(sqlite3.connect(database)) as native:
            for identity, normal_card, rank_card, normal_navi, rank_navi, normal_icon, rank_icon in native.execute(
                "SELECT unit_id,normal_card_id,rank_max_card_id,normal_unit_navi_asset_id,rank_max_unit_navi_asset_id,normal_icon_asset,rank_max_icon_asset FROM unit_m ORDER BY unit_id"
            ):
                if identity in custom_ids:
                    cards.extend(
                        [
                            {
                                "unit_id": identity,
                                "rank": 1,
                                "card_id": normal_card,
                                "unit_navi_asset_id": normal_navi,
                                "asset": normal_icon,
                            },
                            {
                                "unit_id": identity,
                                "rank": 2,
                                "card_id": rank_card,
                                "unit_navi_asset_id": rank_navi,
                                "asset": rank_icon,
                            },
                        ]
                    )
        compiler_support.write_json(
            output / "custom_card_art.json", {"schema_version": 1, "base_client_version": "59.4", "cards": cards}
        )
    package_members = {"db/unit/unit.db_": database}
    if cards:
        package_members["db/unit/custom_card_art.json"] = output / "custom_card_art.json"
    temporary = output / "unit_db.zip"
    compiler_support.write_zip(temporary, package_members)
    package = output / "client/update" / f"unit_db_{compiler_support.digest_file(temporary)[:8]}.zip"
    package.parent.mkdir(parents=True)
    temporary.replace(package)
    if manifest:
        digest = hashlib.sha256(compiler_support.json_bytes(manifest)).hexdigest()[:8]
        compiler_support.write_zip(output / "client/update" / f"unit_assets_{digest}.zip", assets)
    resolved_output = output.resolve()
    _, asset_files = unit_catalog._read_assets(resolved_output)
    files = (database.resolve(), catalog.resolve(), resolved_output / "catalog_meta.json", *asset_files)
    signatures = tuple(item_catalog._signature(path) for path in (*files, package.resolve()))
    unit_catalog._validate_bundle(resolved_output, package.resolve(), False, files, signatures)
    return output

"""Validate and serve the active native unit catalog and client artifacts."""

import contextlib
import dataclasses
import functools
import hashlib
import json
import pathlib
import re
import sqlite3
import zipfile
import zlib

import fastapi

from . import item_catalog, song_catalog


class UnitCatalogError(RuntimeError):
    """An installed unit module is incomplete or inconsistent."""


@dataclasses.dataclass(frozen=True)
class UnitBundle:
    directory: pathlib.Path
    database: pathlib.Path
    package: pathlib.Path | None
    asset_package: pathlib.Path | None
    assets: song_catalog.AssetManifest
    limits: dict[int, int]


_NATIVE_SCHEMA_SHA256 = "6eb3ce181cd2e98505b1b3fbe76eca188d1dfceea6daea96bb0bc65ba4b19add"
_CATALOG_COLUMNS = {
    "units": (
        "unit_id",
        "unit_number",
        "rarity",
        "color",
        "kind",
        "unit_type_id",
        "name",
        "title",
        "skill_id",
        "leader_type",
        "is_custom",
        "unit_level_limit_id",
        "search_text",
        "card_json",
        "override_json",
        "native_json",
    ),
    "unit_limit_curves": ("unit_id", "unit_level_limit_id"),
    "unit_tags": ("unit_id", "tag_id"),
    "unit_albums": ("unit_id", "album_id"),
    "catalog_documents": ("name", "document_json"),
}
_CATALOG_INDEXES = {
    "units_number",
    "units_facets",
    "units_person",
    "units_name",
    "unit_limit_curves_id",
    "unit_tags_tag",
    "unit_albums_album",
}
_CATALOG_DOCUMENTS = {
    "aliases",
    "centers",
    "custom-rules",
    "editor-rules",
    "en",
    "growth",
    "limitGrowth",
    "people",
    "relationships",
    "series",
    "skillLevels",
    "tags",
    "zh",
}
_CATALOG_CARD_COLUMNS = {
    "unit_number": "no",
    "rarity": "rarity",
    "color": "color",
    "kind": "kind",
    "unit_type_id": "who",
    "name": "name",
    "title": "title",
    "skill_id": "sid",
    "leader_type": "lead",
}


def _required_file(directory: pathlib.Path, relative: str) -> pathlib.Path:
    return item_catalog._item_file(directory, relative)


def _digest(path: pathlib.Path) -> str:
    return item_catalog._database_digest(path, item_catalog._signature(path))


def _canonical(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def _read_assets(directory: pathlib.Path) -> tuple[dict, tuple[pathlib.Path, ...]]:
    manifest = _required_file(directory, "assets_manifest.json")
    value = json.loads(manifest.read_bytes())
    if not isinstance(value, dict) or set(value) != {"assets"} or not isinstance(value["assets"], dict):
        raise ValueError("Invalid units assets manifest")
    assets = value["assets"]
    files = [manifest]
    for virtual, record in sorted(assets.items()):
        if (
            not isinstance(virtual, str)
            or song_catalog._relative_parts(virtual) is None
            or not virtual.startswith(("assets/", "en/assets/"))
            or not virtual.endswith(".png")
            or not isinstance(record, dict)
            or set(record) != {"path", "size", "md5", "sha256"}
            or type(record["size"]) is not int
            or record["size"] <= 0
            or not isinstance(record["path"], str)
            or not re.fullmatch(r"assets/[0-9a-f]{64}\.png", record["path"])
            or not isinstance(record["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])
            or record["path"] != f"assets/{record['sha256']}.png"
            or not isinstance(record["md5"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", record["md5"])
        ):
            raise ValueError("Invalid unit asset record")
        files.append(_required_file(directory, record["path"]))
    if assets:
        name = f"unit_assets_{hashlib.sha256(_canonical(assets)).hexdigest()[:8]}.zip"
        files.append(_required_file(directory, f"client/update/{name}"))
    return assets, tuple(files)


def _package(directory: pathlib.Path) -> pathlib.Path | None:
    update = directory / "client" / "update"
    if update.is_symlink() or (directory / "client").is_symlink():
        raise ValueError("Unsafe unit update directory")
    if (directory / "client").exists() and not (directory / "client").is_dir():
        raise ValueError("Invalid unit client directory")
    if not update.exists():
        return None
    if not update.is_dir():
        raise ValueError("Invalid unit update directory")
    candidates = sorted(update.glob("unit_db_*.zip"))
    if not candidates:
        return None
    if len(candidates) != 1 or re.fullmatch(r"unit_db_[0-9a-f]{8}\.zip", candidates[0].name) is None:
        raise ValueError("Expected exactly one named unit database update package")
    return _required_file(directory, f"client/update/{candidates[0].name}")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _catalog_json(value: object) -> object:
    if not isinstance(value, str):
        raise TypeError("Invalid unit catalog JSON")
    return json.loads(value, parse_constant=_reject_json_constant)


def _validate_catalog_contents(
    native: sqlite3.Connection, index: sqlite3.Connection
) -> tuple[dict, set[int], set[str], bool]:
    documents = {}
    for name, value in index.execute("SELECT name, document_json FROM catalog_documents"):
        if not isinstance(name, str) or not name or name in documents:
            raise ValueError("Invalid unit catalog document name")
        documents[name] = _catalog_json(value)
    if not _CATALOG_DOCUMENTS <= documents.keys() or any(
        not isinstance(documents[name], dict) for name in _CATALOG_DOCUMENTS
    ):
        raise ValueError("Incomplete or invalid unit catalog documents")

    native.row_factory = sqlite3.Row
    native_rows = {row["unit_id"]: dict(row) for row in native.execute("SELECT * FROM unit_m")}
    indexed = {}
    custom_ids = set()
    has_overrides = False
    asset_paths: set[str] = set()
    expected_relations = {"unit_tags": set(), "unit_albums": set()}
    for values in index.execute("SELECT * FROM units"):
        row = dict(zip(_CATALOG_COLUMNS["units"], values, strict=True))
        identity = row["unit_id"]
        if type(identity) is not int or identity in indexed or identity not in native_rows:
            raise ValueError("Native and catalog unit identities differ")
        card = _catalog_json(row["card_json"])
        override = _catalog_json(row["override_json"])
        has_overrides = has_overrides or bool(override)
        stored_native = _catalog_json(row["native_json"])
        if (
            type(row["is_custom"]) is not int
            or row["is_custom"] not in (0, 1)
            or bool(row["is_custom"]) != (identity >= 1000001)
            or not isinstance(card, dict)
            or type(card.get("id")) is not int
            or card["id"] != identity
            or not isinstance(override, dict)
            or not isinstance(override.get("asset_overrides", {}), dict)
            or (
                row["is_custom"]
                and (
                    not isinstance(override.get("art"), dict)
                    or set(override["art"]) not in ({"main"}, {"main", "awakened"})
                )
            )
            or stored_native != native_rows[identity]
            or not isinstance(row["search_text"], str)
            or any(column not in card or row[name] != card[column] for name, column in _CATALOG_CARD_COLUMNS.items())
        ):
            raise ValueError(f"Invalid unit catalog row: {identity}")
        for table, field, document in (("unit_tags", "tag", "tags"), ("unit_albums", "album", "series")):
            relations = card.get(field)
            if not isinstance(relations, list) or any(
                type(value) is not int or str(value) not in documents[document] for value in relations
            ):
                raise ValueError(f"Invalid unit catalog {field} references: {identity}")
            expected_relations[table].update((identity, value) for value in relations)
        indexed[identity] = row["unit_level_limit_id"]
        asset_paths.update(override.get("asset_overrides", {}))
        if row["is_custom"]:
            custom_ids.add(identity)
            asset_paths.update(f"assets/image/units/custom/{identity}/{slot}.png" for slot in override["art"])
    if not native_rows or set(native_rows) != set(indexed):
        raise ValueError("Native and catalog unit identities differ")
    for table, expected in expected_relations.items():
        rows = index.execute(f"SELECT * FROM {table}").fetchall()
        if len(rows) != len(set(rows)) or set(rows) != expected:
            raise ValueError(f"Invalid unit catalog relationship table: {table}")
    return indexed, custom_ids, asset_paths, has_overrides


def _validate_databases(
    database: pathlib.Path, catalog: pathlib.Path, metadata: dict, baseline: bool
) -> tuple[dict[int, int], list[dict], set[str], bool]:
    with (
        contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as native,
        contextlib.closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as index,
    ):
        for connection in (native, index):
            if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("Unit database integrity check failed")
        schema = native.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE type IN ('table', 'index') ORDER BY type, name"
        ).fetchall()
        schema_bytes = json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode()
        if hashlib.sha256(schema_bytes).hexdigest() != _NATIVE_SCHEMA_SHA256:
            raise ValueError("Incomplete native unit schema")
        tables = {row[0] for row in index.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {row[0] for row in index.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        if tables != set(_CATALOG_COLUMNS) or not _CATALOG_INDEXES <= indexes:
            raise ValueError("Incomplete indexed unit catalog schema")
        for table, columns in _CATALOG_COLUMNS.items():
            if tuple(row[1] for row in index.execute(f'PRAGMA table_info("{table}")')) != columns:
                raise ValueError(f"Invalid unit catalog columns: {table}")
        indexed, custom_ids, asset_paths, has_overrides = _validate_catalog_contents(native, index)
        curve_rows = index.execute("SELECT unit_id, unit_level_limit_id FROM unit_limit_curves").fetchall()
        curves = dict(curve_rows)
        expected = {identity: curve for identity, curve in indexed.items() if curve is not None}
        if (
            len(curve_rows) != len(curves)
            or expected != curves
            or any(
                type(identity) is not int or type(curve) is not int or curve <= 0 for identity, curve in curves.items()
            )
            or metadata["unit_level_limit_ids"] != {str(identity): curve for identity, curve in curves.items()}
        ):
            raise ValueError("Unit level limit mappings differ")
        valid_curves = {row[0] for row in native.execute("SELECT unit_level_limit_id FROM unit_level_limit_m")}
        patterns = {
            identity: (count, first, last)
            for identity, count, first, last in native.execute(
                "SELECT unit_level_limit_id, count(DISTINCT unit_level), min(unit_level), max(unit_level) "
                "FROM unit_level_limit_pattern_m GROUP BY unit_level_limit_id"
            )
        }
        eligible = {
            identity
            for (identity,) in native.execute(
                "SELECT u.unit_id FROM unit_m AS u "
                "JOIN unit_level_up_pattern_m AS p ON p.unit_level_up_pattern_id = u.unit_level_up_pattern_id "
                "WHERE u.rarity = 4 GROUP BY u.unit_id HAVING COUNT(*) = 100"
            )
        }
        if baseline and not curves and not metadata["unit_level_limit_ids"] and not custom_ids and not has_overrides:
            if 1 not in valid_curves or patterns.get(1) != (401, 100, 500):
                raise ValueError("Default unit level limit curve is missing or incomplete")
            curves = dict.fromkeys(eligible, 1)
        elif not eligible <= curves.keys():
            raise ValueError("Unit level limit mappings omit limit-capable units")
        if any(curve not in valid_curves or patterns.get(curve) != (401, 100, 500) for curve in curves.values()):
            raise ValueError("Mapped unit level limit curve is missing or incomplete")
        custom_cards = []
        if custom_ids:
            for (
                identity,
                normal_card,
                ranked_card,
                normal_navi,
                ranked_navi,
                normal_icon,
                ranked_icon,
            ) in native.execute(
                "SELECT unit_id, normal_card_id, rank_max_card_id, normal_unit_navi_asset_id, "
                "rank_max_unit_navi_asset_id, normal_icon_asset, rank_max_icon_asset FROM unit_m ORDER BY unit_id"
            ):
                if identity in custom_ids:
                    for rank, card, navi, asset in (
                        (1, normal_card, normal_navi, normal_icon),
                        (2, ranked_card, ranked_navi, ranked_icon),
                    ):
                        custom_cards.append(
                            {
                                "unit_id": identity,
                                "rank": rank,
                                "card_id": card,
                                "unit_navi_asset_id": navi,
                                "asset": asset,
                            }
                        )
        return curves, custom_cards, asset_paths, has_overrides


def _validate_assets(directory: pathlib.Path, assets: dict, files: tuple[pathlib.Path, ...]) -> pathlib.Path | None:
    for (_, record), path in zip(sorted(assets.items()), files[1 : len(assets) + 1], strict=True):
        if path.stat().st_size != record["size"]:
            raise ValueError("Unit asset size differs from manifest")
        with path.open("rb") as stream:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                raise ValueError("Unit asset is not PNG")
            stream.seek(0)
            md5 = hashlib.md5(usedforsecurity=False)
            sha256 = hashlib.sha256()
            while chunk := stream.read(65536):
                md5.update(chunk)
                sha256.update(chunk)
        if md5.hexdigest() != record["md5"] or sha256.hexdigest() != record["sha256"]:
            raise ValueError("Unit asset checksum differs from manifest")
    if not assets:
        return None
    package = files[-1]
    item_catalog._verify_item_zip(package, assets)
    return package


@functools.lru_cache(maxsize=8)
def _validate_bundle(
    directory: pathlib.Path,
    package: pathlib.Path | None,
    baseline: bool,
    files: tuple[pathlib.Path, ...],
    signatures: tuple[tuple[int, int, int, int, int], ...],
) -> UnitBundle:
    database, catalog, metadata_path, *asset_files = files
    metadata = json.loads(metadata_path.read_bytes())
    if (
        not isinstance(metadata, dict)
        or type(metadata.get("schema_version")) is not int
        or metadata["schema_version"] != 1
        or metadata.get("base_client_version") != "59.4"
        or not isinstance(metadata.get("revision"), str)
        or not isinstance(metadata.get("built_at"), str)
        or not isinstance(metadata.get("unit_level_limit_ids"), dict)
    ):
        raise ValueError("Invalid unit catalog metadata")
    limits, custom_cards, expected_assets, has_overrides = _validate_databases(database, catalog, metadata, baseline)
    assets, current_asset_files = _read_assets(directory)
    if tuple(asset_files) != current_asset_files:
        raise ValueError("Unit asset files changed during validation")
    if set(assets) != expected_assets:
        raise ValueError("Unit asset manifest differs from catalog artwork and overrides")
    asset_package = _validate_assets(directory, assets, current_asset_files)
    sidecar = directory / "custom_card_art.json"
    if package is None and (
        not baseline or custom_cards or has_overrides or assets or sidecar.exists() or sidecar.is_symlink()
    ):
        raise ValueError("Missing unit database update package")
    expected = {"db/unit/unit.db_": {"size": database.stat().st_size, "sha256": _digest(database)}}
    if custom_cards or sidecar.exists() or sidecar.is_symlink():
        sidecar = _required_file(directory, "custom_card_art.json")
        value = json.loads(sidecar.read_bytes())
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != 1
            or value.get("base_client_version") != "59.4"
            or value.get("cards") != custom_cards
        ):
            raise ValueError("Invalid custom card artwork sidecar")
        expected["db/unit/custom_card_art.json"] = {"size": sidecar.stat().st_size, "sha256": _digest(sidecar)}
    if package is not None:
        if _digest(package)[:8] != package.stem.removeprefix("unit_db_"):
            raise ValueError("Unit database package checksum differs from its name")
        item_catalog._verify_item_zip(package, expected)
    return UnitBundle(
        directory,
        database,
        package,
        asset_package,
        song_catalog.AssetManifest.model_validate({"assets": assets}),
        limits,
    )


def get_bundle() -> UnitBundle | None:
    """Return the active bundle; fall back only when the units module is absent."""
    directory = None
    try:
        directory = song_catalog.module_root("units")
        if directory is None:
            return None
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("Units directory is missing or is a symlink")
        baseline = song_catalog.is_base_module(directory, "units")
        database = _required_file(directory, "unit.db_")
        catalog = _required_file(directory, "unit_catalog.sqlite")
        metadata = _required_file(directory, "catalog_meta.json")
        package = _package(directory)
        _, asset_files = _read_assets(directory)
        files = (database, catalog, metadata, *asset_files)
        sidecar = directory / "custom_card_art.json"
        signatures = tuple(item_catalog._signature(path) for path in (*files, *((package,) if package else ())))
        if sidecar.exists() or sidecar.is_symlink():
            signatures += (item_catalog._signature(_required_file(directory, "custom_card_art.json")),)
        return _validate_bundle(directory, package, baseline, files, signatures)
    except (
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        KeyError,
        sqlite3.Error,
        zipfile.BadZipFile,
        zlib.error,
    ) as error:
        raise UnitCatalogError(f"Invalid installed units bundle at {directory}: {error}") from error


def get_unit_db_path() -> pathlib.Path | None:
    bundle = get_bundle()
    return bundle.database if bundle else None


def get_unit_level_limit_id(unit_id: int) -> int | None:
    bundle = get_bundle()
    return bundle.limits.get(unit_id, 0) if bundle else None


@functools.lru_cache(maxsize=256)
def _legacy_rarity(database: pathlib.Path, signature: tuple[int, int, int, int, int], unit_id: int) -> int:
    with contextlib.closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT rarity FROM unit_m WHERE unit_id = ?", (unit_id,)).fetchone()
    if row is None:
        raise UnitCatalogError(f"Legacy unit {unit_id} is missing")
    return row[0]


def get_legacy_unit_rarity(unit_id: int) -> int:
    """Read rarity for a stale isolated curve after returning to legacy data."""
    from ..download import download

    database = pathlib.Path(download.CURRENT_BACKEND.get_db_path("unit"))
    try:
        return _legacy_rarity(database, item_catalog._signature(database), unit_id)
    except (OSError, sqlite3.Error) as error:
        raise UnitCatalogError(f"Cannot resolve legacy unit {unit_id}: {error}") from error


def get_update_packages() -> list[tuple[pathlib.Path, int]]:
    bundle = get_bundle()
    if bundle is None:
        return []
    return [(path, path.stat().st_size) for path in (bundle.package, bundle.asset_package) if path is not None]


def get_unit_db_update_package() -> tuple[pathlib.Path, int] | None:
    bundle = get_bundle()
    return (bundle.package, bundle.package.stat().st_size) if bundle and bundle.package else None


def get_unit_assets_update_package() -> tuple[pathlib.Path, int] | None:
    bundle = get_bundle()
    return (bundle.asset_package, bundle.asset_package.stat().st_size) if bundle and bundle.asset_package else None


def resolve_public_file(rel_path: str) -> pathlib.Path | None:
    parts = song_catalog._relative_parts(rel_path)
    if parts is None or len(parts) < 3 or parts[0] != "units" or parts[1] not in ("assets", "client"):
        return None
    if not song_catalog._public_parts(parts[2:]):
        return None
    bundle = get_bundle()
    return song_catalog._module_file(bundle.directory, parts[1:]) if bundle else None


def get_asset_override(virtual_path: str) -> song_catalog.AssetOverride | None:
    name = virtual_path.removeprefix("external/")
    if song_catalog._relative_parts(name) is None:
        return None
    bundle = get_bundle()
    return bundle.assets.assets.get(name) if bundle else None


def public_file_url(request: fastapi.Request, rel_path: str) -> str:
    return song_catalog.public_file_url(request, rel_path)

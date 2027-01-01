"""Resolve installed item masters, client update packages and icon previews."""

import contextlib
import functools
import hashlib
import json
import pathlib
import re
import sqlite3
import zipfile
import zlib

import fastapi
import pydantic

from . import song_catalog

from typing import Any


class CatalogMetadata(pydantic.BaseModel):
    revision: str = ""
    built_at: str = ""
    documents: dict[str, dict[str, dict[str, Any]]] = pydantic.Field(default_factory=dict)


class ItemCatalogError(RuntimeError):
    """An installed item module is incomplete or inconsistent."""


def _signature(path: pathlib.Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


@functools.lru_cache(maxsize=8)
def _database_digest(path: pathlib.Path, signature: tuple[int, int, int, int, int]) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


# The table set and column order are fixed by the 59.4 items/global/schema.sql.
ITEM_TABLE_COLUMNS = {
    "award_m": (
        "award_id",
        "name",
        "name_en",
        "description",
        "description_en",
        "img_asset",
        "img_asset_en",
        "sort",
        "di_asset_display_flag",
        "release_tag",
        "_encryption_release_id",
    ),
    "background_flash_m": (
        "background_flash_param_id",
        "flash_asset",
        "movie_name",
        "start_frame",
        "release_tag",
        "_encryption_release_id",
    ),
    "background_m": (
        "background_id",
        "name",
        "name_en",
        "description",
        "description_en",
        "img_asset",
        "thumbnail_asset",
        "sort",
        "background_shader_param_id",
        "background_flash_param_id",
        "release_tag",
        "_encryption_release_id",
    ),
    "background_shader_param_m": (
        "background_shader_param_id",
        "type_id",
        "params",
        "release_tag",
        "_encryption_release_id",
    ),
    "buff_item_m": ("item_id", "buff_type", "buff_logic", "buff_amount", "limit_logic", "limit_amount", "event_id"),
    "buff_item_use_limit_time_m": ("buff_item_use_limit_time_id", "start_time", "end_time"),
    "change_delegate_item_amount_m": ("unit_rarity", "item_rarity", "amount", "cost_game_coin_amount"),
    "change_delegate_item_m": ("item_id", "unit_type_id", "rarity"),
    "item_exchange_m": ("item_id", "next_item_id", "amount", "game_coin_amount"),
    "item_expire_m": ("add_type", "item_id", "expire_date"),
    "kg_item_m": (
        "item_id",
        "item_tab_id",
        "name",
        "name_en",
        "item_category_id",
        "item_sub_category_id",
        "effect_value",
        "image_asset",
        "image_asset_en",
        "icon_image_asset",
        "icon_image_asset_en",
        "description",
        "description_en",
        "rank",
        "enhancement_exp_id",
        "enhancement_pattern_id",
        "merchandise_group_id",
        "merchandise_flag",
        "release_tag",
        "_encryption_release_id",
    ),
    "live_notes_icon_asset_m": (
        "live_notes_icon_id",
        "tap_type",
        "attribute_id",
        "icon_asset",
        "release_tag",
        "_encryption_release_id",
    ),
    "live_notes_icon_m": ("live_notes_icon_id", "name", "name_en", "sort", "release_tag", "_encryption_release_id"),
    "live_se_group_m": ("live_se_id", "live_se_asset_type", "se_asset", "release_tag", "_encryption_release_id"),
    "live_se_m": ("live_se_id", "name", "name_en", "description", "description_en", "sort"),
    "lottery_ticket_item_m": ("item_id", "lottery_ticket_id"),
    "memories_m": (
        "memories_id",
        "img_asset",
        "background_shader_param_id",
        "background_flash_param_id",
        "release_tag",
        "_encryption_release_id",
    ),
    "recovery_item_m": (
        "recovery_item_id",
        "name",
        "name_en",
        "recovery_type",
        "recovery_value",
        "small_asset",
        "small_asset_en",
        "middle_asset",
        "middle_asset_en",
        "large_asset",
        "large_asset_en",
        "description",
        "description_en",
        "release_tag",
        "_encryption_release_id",
    ),
    "unit_enhance_item_m": ("item_id", "unit_id", "rarity", "enhance_type", "enhance_amount"),
    "unit_reinforce_item_m": ("item_id", "reinforce_type", "addition_value", "event_id"),
    "unit_reinforce_item_target_unit_m": ("item_id", "unit_id"),
    "user_rank_up_item_m": ("item_id", "use_limit_rank", "use_limit_rank_min"),
}


def _item_file(directory: pathlib.Path, relative: str) -> pathlib.Path:
    """Resolve a required bundle file without traversal or symlinks."""
    if (
        not isinstance(relative, str)
        or not relative
        or any(part in ("", ".", "..") for part in relative.split("/"))
        or any(ord(character) < 32 or ord(character) == 127 or character in "\\:" for character in relative)
    ):
        raise ValueError("Unsafe item bundle path")
    path = directory
    if path.is_symlink():
        raise ValueError("Unsafe item bundle directory")
    for part in relative.split("/"):
        path = path / part
        if path.is_symlink():
            raise ValueError("Unsafe item bundle symlink")
    if not path.is_file():
        raise ValueError("Missing required item artifact: " + relative)
    return path


def _validate_item_documents(connection: sqlite3.Connection, documents: dict) -> set[str]:
    """Match metadata counts, identities and rows to both master tables."""
    overrides: set[str] = set()
    for kind, table, key in (("general", "kg_item_m", "item_id"), ("recovery", "recovery_item_m", "recovery_item_id")):
        cursor = connection.execute(f'SELECT * FROM "{table}"')
        columns = [column[0] for column in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        identities = {row[key] for row in rows}
        if (
            not rows
            or len(identities) != len(rows)
            or any(type(identity) is not int or identity <= 0 for identity in identities)
        ):
            raise ValueError("Empty or invalid item master identities: " + kind)
        declared = documents[kind]
        if set(declared) != {str(identity) for identity in identities}:
            raise ValueError("Item catalog counts or identities differ from database: " + kind)
        for row in rows:
            document = declared[str(row[key])]
            if (
                not isinstance(document, dict)
                or document.get("item") != row
                or document.get("origin") not in ("official", "custom")
                or type(document.get("archived")) is not bool
                or not isinstance(document.get("asset_overrides"), dict)
            ):
                raise ValueError("Item metadata row differs from database")
            if (
                kind == "general"
                and row[key] in (2, 3, 4)
                and (row["item_category_id"] != row[key] or document["origin"] != "official" or document["archived"])
            ):
                raise ValueError("Invalid protected currency metadata or category")
            for virtual, filename in document["asset_overrides"].items():
                icons = {
                    value.removeprefix("external/")
                    for field, value in row.items()
                    if field.endswith(("_asset", "_asset_en")) and isinstance(value, str)
                }
                if virtual not in icons or not isinstance(filename, str) or not filename.endswith(".png"):
                    raise ValueError("Invalid item metadata asset override")
                overrides.add(virtual)
        if kind == "general" and not {2, 3, 4} <= identities:
            raise ValueError("Item catalog is missing protected currencies")
    return overrides


def _validate_item_database(database: pathlib.Path, documents: dict) -> set[str]:
    """Check the complete 59.4 schema and its metadata-backed master rows."""
    with contextlib.closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Item database integrity check failed")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables != set(ITEM_TABLE_COLUMNS):
            raise ValueError("Item database must contain the complete 22-table schema")
        for table, expected in ITEM_TABLE_COLUMNS.items():
            columns = tuple(row[1] for row in connection.execute(f'PRAGMA table_info("{table}")'))
            if columns != expected:
                raise ValueError("Incomplete item table columns: " + table)
        return _validate_item_documents(connection, documents)


def _verify_item_zip(package: pathlib.Path, expected: dict[str, dict]) -> None:
    """Verify exact member identities, lengths, CRCs and payload hashes."""
    with zipfile.ZipFile(package) as archive:
        members = archive.infolist()
        if len(members) != len(expected) or {member.filename for member in members} != set(expected):
            raise ValueError("Item client package members differ from manifest")
        for member in members:
            record = expected[member.filename]
            if member.is_dir() or member.file_size != record["size"]:
                raise ValueError("Invalid item client package member size")
            with archive.open(member) as payload:
                checksum = hashlib.sha256()
                while content := payload.read(64 * 1024):
                    checksum.update(content)
                if checksum.hexdigest() != record["sha256"]:
                    raise ValueError("Item client package payload differs from manifest")


def _validate_item_assets(directory: pathlib.Path, declared: set[str]) -> None:
    """Require valid blobs and a matching icon update ZIP for every override."""
    value = json.loads(_item_file(directory, "assets_manifest.json").read_bytes())
    if not isinstance(value, dict) or set(value) != {"assets"} or not isinstance(value["assets"], dict):
        raise ValueError("Invalid item assets manifest")
    assets = value["assets"]
    if set(assets) != declared:
        raise ValueError("Item asset manifest differs from metadata overrides")
    for virtual, record in assets.items():
        if (
            not isinstance(virtual, str)
            or not virtual.startswith(("assets/", "en/assets/"))
            or not virtual.endswith(".png")
            or not isinstance(record, dict)
            or set(record) != {"path", "size", "md5", "sha256"}
            or type(record["size"]) is not int
            or record["size"] <= 0
            or not isinstance(record["path"], str)
            or not record["path"].startswith("assets/")
            or not record["path"].endswith(".png")
            or not isinstance(record["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", record["sha256"]) is None
            or not isinstance(record["md5"], str)
            or re.fullmatch(r"[0-9a-f]{32}", record["md5"]) is None
        ):
            raise ValueError("Invalid item asset manifest record")
        # Validate the virtual ZIP path with the same portable-path rules.
        if any(part in ("", ".", "..") for part in virtual.split("/")) or any(
            ord(character) < 32 or ord(character) == 127 or character in "\\:" for character in virtual
        ):
            raise ValueError("Unsafe item virtual path")
        path = _item_file(directory, record["path"])
        if path.stat().st_size != record["size"]:
            raise ValueError("Item asset blob size differs from manifest")
        with path.open("rb") as stream:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                raise ValueError("Item asset blob is not PNG")
            stream.seek(0)
            sha256, md5 = hashlib.sha256(), hashlib.md5()
            while content := stream.read(64 * 1024):
                sha256.update(content)
                md5.update(content)
        if sha256.hexdigest() != record["sha256"] or md5.hexdigest() != record["md5"]:
            raise ValueError("Item asset blob checksum differs from manifest")
    if assets:
        canonical = (json.dumps(assets, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()
        digest = hashlib.sha256(canonical).hexdigest()[:8]
        package = _item_file(directory, f"client/update/item_assets_{digest}.zip")
        _verify_item_zip(package, assets)


def _validate_item_files(
    database: pathlib.Path, metadata: pathlib.Path, package: pathlib.Path | None, digest: str
) -> None:
    """Verify item metadata, SQLite integrity and the matching client payload."""
    value = json.loads(metadata.read_bytes())
    if (
        not isinstance(value, dict)
        or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
        or value.get("base_client_version") != "59.4"
        or not isinstance(value.get("revision"), str)
        or not isinstance(value.get("built_at"), str)
        or not isinstance(value.get("documents"), dict)
        or set(value["documents"]) != {"general", "recovery"}
        or any(not isinstance(value["documents"].get(kind), dict) for kind in ("general", "recovery"))
    ):
        raise ValueError("Invalid item catalog metadata")
    directory = database.parent
    declared = _validate_item_database(database, value["documents"])
    if package is not None:
        _verify_item_zip(package, {"db/item/item.db_": {"size": database.stat().st_size, "sha256": digest}})
    _validate_item_assets(directory, declared)


@functools.lru_cache(maxsize=8)
def _asset_records(path: pathlib.Path, signature: tuple[int, int, int, int, int]) -> dict:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict) or set(value) != {"assets"} or not isinstance(value["assets"], dict):
        raise ValueError("Invalid item assets manifest")
    return value["assets"]


def _asset_signatures(directory: pathlib.Path) -> tuple[tuple[int, int, int, int, int], ...]:
    """Include every required asset artifact in the validation cache generation."""
    manifest = _item_file(directory, "assets_manifest.json")
    signature = _signature(manifest)
    assets = _asset_records(manifest, signature)
    result = [signature]
    for virtual, record in sorted(assets.items()):
        if not isinstance(record, dict):
            raise TypeError("Invalid item asset record")
        source = record.get("path")
        if not isinstance(source, str):
            raise TypeError("Invalid item asset source")
        result.append(_signature(_item_file(directory, source)))
    if assets:
        canonical = (json.dumps(assets, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()
        digest = hashlib.sha256(canonical).hexdigest()[:8]
        result.append(_signature(_item_file(directory, f"client/update/item_assets_{digest}.zip")))
    return tuple(result)


@functools.lru_cache(maxsize=8)
def _valid_bundle(
    database: pathlib.Path,
    metadata: pathlib.Path,
    package: pathlib.Path | None,
    digest: str,
    signatures: tuple[tuple[int, int, int, int, int], ...],
) -> bool:
    try:
        _validate_item_files(database, metadata, package, digest)
        return True
    except (OSError, RuntimeError, ValueError, sqlite3.Error, zipfile.BadZipFile, zlib.error):
        return False


def get_item_db_path() -> pathlib.Path | None:
    directory = None
    try:
        directory = song_catalog.module_root("items")
        if directory is None:
            return None
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("Invalid item module directory")
        database = _item_file(directory, "item.db_")
        metadata = _item_file(directory, "catalog_meta.json")
        signature = _signature(database)
        digest = _database_digest(database, signature)
        update = directory / "client" / "update"
        client = directory / "client"
        if (
            update.is_symlink()
            or client.is_symlink()
            or (client.exists() and not client.is_dir())
            or (update.exists() and not update.is_dir())
        ):
            raise ValueError("Invalid item update directory")
        candidates = sorted(update.glob("item_db_*.zip")) if update.is_dir() else []
        baseline = song_catalog.is_base_module(directory, "items")
        if not candidates and not baseline:
            raise ValueError("Missing item database update package")
        if candidates and (len(candidates) != 1 or candidates[0].name != f"item_db_{digest[:8]}.zip"):
            raise ValueError("Invalid item database update package name")
        package = _item_file(directory, f"client/update/{candidates[0].name}") if candidates else None
        signatures = (signature, _signature(metadata), *_asset_signatures(directory))
        if package is not None:
            signatures += (_signature(package),)
        if _valid_bundle(
            database,
            metadata,
            package,
            digest,
            signatures,
        ):
            return database
        raise ValueError("Item bundle validation failed")
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise ItemCatalogError(f"Invalid installed items bundle at {directory}: {error}") from error


@functools.lru_cache(maxsize=8)
def _read_item_model[Model: pydantic.BaseModel](
    model: type[Model], path: pathlib.Path, signature: tuple[int, int, int, int, int]
) -> Model:
    return model.model_validate_json(path.read_bytes())


def _load_model[Model: pydantic.BaseModel](model: type[Model], filename: str) -> Model | None:
    database = get_item_db_path()
    if database is None:
        return None
    path = song_catalog._module_file(database.parent, [filename])
    if path is None:
        return None
    try:
        return _read_item_model(model, path, _signature(path))
    except (OSError, ValueError):
        return None


def get_metadata() -> CatalogMetadata:
    return _load_model(CatalogMetadata, "catalog_meta.json") or CatalogMetadata()


def get_asset_manifest() -> song_catalog.AssetManifest:
    return _load_model(song_catalog.AssetManifest, "assets_manifest.json") or song_catalog.AssetManifest(assets={})


def validate_active_bundle() -> pathlib.Path | None:
    """Strictly verify the active items database, metadata, and asset manifest."""
    database = get_item_db_path()
    if database is None:
        return None
    directory = database.parent
    try:
        for model, filename in (
            (CatalogMetadata, "catalog_meta.json"),
            (song_catalog.AssetManifest, "assets_manifest.json"),
        ):
            path = _item_file(directory, filename)
            _read_item_model(model, path, _signature(path))
        return database
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as error:
        raise ItemCatalogError(f"Invalid installed items bundle at {directory}: {error}") from error


def resolve_public_file(rel_path: str) -> pathlib.Path | None:
    parts = song_catalog._relative_parts(rel_path)
    if parts is None or len(parts) < 3 or parts[0] != "items":
        return None
    if parts[1] not in ("assets", "client") or not song_catalog._public_parts(parts[2:]):
        return None
    database = get_item_db_path()
    if database is None:
        return None
    return song_catalog._module_file(database.parent, parts[1:])


def get_asset_override(virtual_path: str) -> song_catalog.AssetOverride | None:
    name = virtual_path.removeprefix("external/")
    if song_catalog._relative_parts(name) is None:
        return None
    asset = get_asset_manifest().assets.get(name)
    if asset is not None and asset.path.startswith("assets/") and resolve_public_file(f"items/{asset.path}"):
        return asset
    return None


def get_item_db_update_package() -> tuple[pathlib.Path, int] | None:
    database = get_item_db_path()
    if database is None:
        return None
    try:
        digest = _database_digest(database, _signature(database))[:8]
        package = resolve_public_file(f"items/client/update/item_db_{digest}.zip")
        return (package, package.stat().st_size) if package is not None else None
    except OSError:
        return None


def get_item_assets_update_package() -> tuple[pathlib.Path, int] | None:
    database = get_item_db_path()
    if database is None:
        return None
    try:
        # The build hashes canonical manifest JSON so unchanged icons reuse a package.
        assets = {name: asset.model_dump() for name, asset in get_asset_manifest().assets.items()}
        if not assets:
            return None
        content = (json.dumps(assets, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()
        digest = hashlib.sha256(content).hexdigest()[:8]
        package = resolve_public_file(f"items/client/update/item_assets_{digest}.zip")
        return (package, package.stat().st_size) if package is not None else None
    except (OSError, ValueError):
        return None


def get_update_packages() -> list[tuple[pathlib.Path, int]]:
    return [
        package for package in (get_item_db_update_package(), get_item_assets_update_package()) if package is not None
    ]


def get_official_preview(virtual_path: str) -> song_catalog.OfficialPreview | None:
    name = virtual_path.removeprefix("external/")
    if song_catalog._relative_parts(name) is None or not name.startswith(("assets/image/", "en/assets/image/")):
        return None
    return song_catalog._preview_for_keys([name])


def public_file_url(request: fastapi.Request, rel_path: str) -> str:
    return song_catalog.public_file_url(request, rel_path)

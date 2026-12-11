"""Read the installed static songs module and resolve its client files."""

import functools
import hashlib
import os
import pathlib
import re
import urllib.parse

import fastapi
import pydantic

from ..config import config

_PRIVATE_NAMES = {"beatmaps", "catalog_meta.json", "assets_manifest.json", "manifest.json"}


class CatalogMetadata(pydantic.BaseModel):
    revision: str = ""
    built_at: str = ""
    track_count: pydantic.NonNegativeInt = 0
    setting_count: pydantic.NonNegativeInt = 0
    difficulty_count: pydantic.NonNegativeInt = 0
    track_origins: dict[str, str] = pydantic.Field(default_factory=dict)
    archived_track_ids: frozenset[int] = frozenset()
    disabled_track_ids: frozenset[int] = frozenset()
    disabled_difficulty_ids: frozenset[int] = frozenset()


class AssetOverride(pydantic.BaseModel):
    path: str
    size: pydantic.NonNegativeInt
    md5: str = pydantic.Field(pattern=r"^[0-9a-f]{32}$")
    sha256: str = pydantic.Field(pattern=r"^[0-9a-f]{64}$")


class AssetManifest(pydantic.BaseModel):
    assets: dict[str, AssetOverride]


def _relative_parts(path: str) -> list[str] | None:
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts) or re.search(r"[\\:\x00-\x1f\x7f]", path):
        return None
    return parts


def _contained_file(root: pathlib.Path, parts: list[str]) -> pathlib.Path | None:
    try:
        path = root.joinpath(*parts).resolve(strict=True)
        if path.is_relative_to(root) and path.is_file():
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def get_live_db_path() -> pathlib.Path | None:
    directory = config.get_static_assets_directory()
    if directory is None:
        return None
    try:
        root = directory.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    database = _contained_file(root, ["songs", "live.db_"])
    if database == root / "songs" / "live.db_":
        return database
    return None


def _songs_directory() -> pathlib.Path | None:
    database = get_live_db_path()
    return database.parent if database is not None else None


def get_beatmap_path(filename: str) -> pathlib.Path | None:
    parts = _relative_parts(filename)
    songs = _songs_directory()
    if songs is None or parts is None:
        return None
    path = _contained_file(songs, ["beatmaps", *parts])
    if path is not None and path.is_relative_to(songs / "beatmaps"):
        return path
    return None


@functools.lru_cache(maxsize=8)
def _read_model[Model: pydantic.BaseModel](
    model: type[Model], path: pathlib.Path, modified_ns: int, size: int
) -> Model:
    return model.model_validate_json(path.read_bytes())


def _load_model[Model: pydantic.BaseModel](model: type[Model], filename: str) -> Model | None:
    songs = _songs_directory()
    if songs is None:
        return None
    path = _contained_file(songs, [filename])
    if path is None:
        return None
    try:
        stat = path.stat()
        return _read_model(model, path, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError):
        return None


_EMPTY_METADATA = CatalogMetadata()


def get_metadata() -> CatalogMetadata:
    return _load_model(CatalogMetadata, "catalog_meta.json") or _EMPTY_METADATA


def is_track_disabled(track_id: int) -> bool:
    return track_id in get_metadata().disabled_track_ids


def is_difficulty_disabled(difficulty_id: int) -> bool:
    return difficulty_id in get_metadata().disabled_difficulty_ids


def _public_parts(parts: list[str]) -> bool:
    return all(
        part.lower() not in _PRIVATE_NAMES and not part.lower().endswith(".db_") and not part.startswith(".previous-")
        for part in parts
    )


def _resolve_public_file(songs: pathlib.Path, parts: list[str]) -> pathlib.Path | None:
    if len(parts) < 2 or parts[0] not in ("assets", "client") or not _public_parts(parts[1:]):
        return None
    path = _contained_file(songs, parts)
    if (
        path is not None
        and path.is_relative_to(songs / parts[0])
        and _public_parts(list(path.relative_to(songs).parts[1:]))
    ):
        return path
    return None


def resolve_public_file(rel_path: str) -> pathlib.Path | None:
    parts = _relative_parts(rel_path)
    songs = _songs_directory()
    if songs is None or parts is None or parts[0] != "songs":
        return None
    return _resolve_public_file(songs, parts[1:])


def get_asset_manifest() -> AssetManifest:
    return _load_model(AssetManifest, "assets_manifest.json") or AssetManifest(assets={})


def get_asset_override(virtual_path: str) -> AssetOverride | None:
    name = virtual_path.replace("\\", "/").lstrip("/").removeprefix("external/").lstrip("/")
    if _relative_parts(name) is None:
        return None
    asset = get_asset_manifest().assets.get(name)
    if asset is not None and asset.path.startswith("assets/") and resolve_public_file(f"songs/{asset.path}"):
        return asset
    return None


@functools.lru_cache(maxsize=4)
def _live_db_sha8(path: pathlib.Path, modified_ns: int, size: int) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()[:8]


def get_live_db_update_package() -> tuple[pathlib.Path, int] | None:
    database = get_live_db_path()
    if database is None:
        return None
    try:
        stat = database.stat()
        sha8 = _live_db_sha8(database, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None
    filename = f"live_db_{sha8}.zip"
    package = _resolve_public_file(database.parent, ["client", "update", filename])
    if package is None or package.name != filename:
        return None
    try:
        with package.open("rb") as source:
            return package, os.fstat(source.fileno()).st_size
    except OSError:
        return None


def get_custom_live_package(live_track_id: int) -> pathlib.Path | None:
    songs = _songs_directory()
    if songs is None:
        return None
    return _resolve_public_file(songs, ["client", "live_packages", f"{live_track_id}.zip"])


def public_file_url(request: fastapi.Request, rel_path: str) -> str:
    base = config.get_static_assets_public_base_url()
    if base:
        prefix = urllib.parse.urljoin(str(request.base_url), base.rstrip("/") + "/")
        return prefix + urllib.parse.quote(rel_path)
    return str(request.url_for("static_asset_file", asset_path=urllib.parse.quote(rel_path)))

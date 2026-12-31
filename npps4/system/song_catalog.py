"""Read the installed static songs module and resolve its client files."""

import contextlib
import dataclasses
import functools
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import stat
import urllib.parse

import fastapi
import pydantic

from . import random_chart
from ..config import config

from typing import Annotated, Literal

_PRIVATE_NAMES = {"beatmaps", "catalog_meta.json", "assets_manifest.json", "manifest.json", "official_audio_index.json"}


class SongCatalogError(RuntimeError):
    """An installed songs module is incomplete or unsafe."""


class CatalogMetadata(pydantic.BaseModel):
    revision: str = ""
    built_at: str = ""
    track_count: pydantic.NonNegativeInt = 0
    setting_count: pydantic.NonNegativeInt = 0
    difficulty_count: pydantic.NonNegativeInt = 0
    random_charts: dict[str, random_chart.Configuration] = pydantic.Field(default_factory=dict)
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


@dataclasses.dataclass(frozen=True)
class OfficialPreview:
    path: pathlib.Path
    content_type: str


class _OfficialPreviewItem(pydantic.BaseModel):
    file: str
    content_type: Literal["image/webp", "image/png", "image/jpeg"]
    size: Annotated[int, pydantic.Field(strict=True, ge=0)]
    sha256: str = pydantic.Field(pattern=r"^[0-9a-f]{64}$")


class _OfficialPreviewManifest(pydantic.BaseModel):
    schema_version: Literal[1]
    items: dict[str, _OfficialPreviewItem]


def _http_url(value: str) -> str:
    url = urllib.parse.urlsplit(value)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.port == 0
        or any(ord(char) <= 32 or char == "\\" for char in value)
    ):
        raise ValueError("Expected an absolute HTTP(S) URL without credentials")
    return value


HttpURL = Annotated[str, pydantic.AfterValidator(_http_url)]
ZipNumber = Annotated[int, pydantic.Field(strict=True, ge=0, le=2**64 - 1)]


class OfficialAudioIndexEntry(pydantic.BaseModel):
    url: HttpURL
    member: str
    local_header_offset: ZipNumber
    compressed_size: ZipNumber
    uncompressed_size: ZipNumber
    compress_type: Annotated[int, pydantic.Field(strict=True)]
    crc32: Annotated[int, pydantic.Field(strict=True, ge=0, le=0xFFFFFFFF)]

    @pydantic.field_validator("member")
    @classmethod
    def _valid_member(cls, value: str) -> str:
        if _relative_parts(value) is None:
            raise ValueError("Invalid ZIP member path")
        return value

    @pydantic.field_validator("compress_type")
    @classmethod
    def _valid_compression(cls, value: int) -> int:
        if value not in (0, 8):
            raise ValueError("Unsupported ZIP compression method")
        return value


class _OfficialAudioIndex(pydantic.BaseModel):
    schema_version: Literal[1]
    base_url: HttpURL
    entries: dict[str, OfficialAudioIndexEntry]

    @pydantic.field_validator("entries")
    @classmethod
    def _valid_paths(cls, entries: dict[str, OfficialAudioIndexEntry]) -> dict[str, OfficialAudioIndexEntry]:
        if any(not path.startswith("assets/sound/") or _relative_parts(path) is None for path in entries):
            raise ValueError("Invalid official audio virtual path")
        return entries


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


def _layer_roots() -> list[pathlib.Path]:
    roots = [config.get_compiled_assets_directory() / "current", config.get_base_assets_directory()]
    return [root.resolve() for root in roots if root is not None and root.is_dir()]


@functools.lru_cache(maxsize=8)
def _manifest_modules(
    path: pathlib.Path, device: int, inode: int, modified_ns: int, changed_ns: int, size: int
) -> frozenset[str]:
    try:
        value = json.loads(path.read_bytes())
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ValueError(f"Invalid release manifest at {path}: {error}") from error
    if not isinstance(value, dict) or not isinstance(value.get("modules"), dict):
        raise ValueError(f"Invalid release manifest at {path}")
    return frozenset(value["modules"])


def module_root(module: str) -> pathlib.Path | None:
    """Select a module without skipping an invalid entry in an earlier layer."""
    for root in _layer_roots():
        directory = root / module
        manifest = root / "manifest.json"
        modules: frozenset[str] = frozenset()
        try:
            manifest_stat = manifest.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(manifest_stat.st_mode):
                raise ValueError(f"Release manifest is a symlink: {manifest}")
            if not stat.S_ISREG(manifest_stat.st_mode):
                raise ValueError(f"Invalid release manifest: {manifest}")
            modules = _manifest_modules(
                manifest,
                manifest_stat.st_dev,
                manifest_stat.st_ino,
                manifest_stat.st_mtime_ns,
                manifest_stat.st_ctime_ns,
                manifest_stat.st_size,
            )
        if directory.exists() or directory.is_symlink() or module in modules:
            return directory
    return None


def is_base_module(directory: pathlib.Path, module: str) -> bool:
    compiled = config.get_compiled_assets_directory() / "current"
    if compiled.is_dir() and compiled.resolve() / module == directory:
        return False
    base = config.get_base_assets_directory()
    return base is not None and base.resolve() / module == directory


def preview_roots() -> list[pathlib.Path]:
    compiled = config.get_compiled_assets_directory()
    base = config.get_base_assets_directory()
    candidates = [compiled / "staged-previews", compiled / "current" / "previews"]
    if base is not None:
        candidates.append(base / "previews")
    roots = []
    for candidate in candidates:
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        root = candidate.resolve()
        if root not in roots:
            roots.append(root)
    return roots


def get_live_db_path() -> pathlib.Path | None:
    songs = None
    try:
        songs = module_root("songs")
        if songs is None:
            return None
        database = _module_file(songs, ["live.db_"]) if not songs.is_symlink() and songs.is_dir() else None
        if database is None:
            raise ValueError("missing or unsafe live.db_")
        return database
    except (OSError, ValueError) as error:
        raise SongCatalogError(f"Invalid installed songs bundle at {songs}: {error}") from error


@functools.lru_cache(maxsize=8)
def _check_live_database(
    path: pathlib.Path, device: int, inode: int, modified_ns: int, changed_ns: int, size: int
) -> bool:
    if size < 16:
        raise ValueError("live.db_ is empty or truncated")
    with path.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\0":
            raise ValueError("live.db_ has an invalid SQLite header")
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("live.db_ integrity check failed")
    return True


def validate_active_bundle(database: pathlib.Path | None = None) -> pathlib.Path | None:
    """Strictly verify the active songs SQLite database and metadata files."""
    live_db = database if database is not None else get_live_db_path()
    if live_db is None:
        return None
    try:
        resolved = live_db.resolve(strict=True)
        db_stat = resolved.stat()
        _check_live_database(
            resolved,
            db_stat.st_dev,
            db_stat.st_ino,
            db_stat.st_mtime_ns,
            db_stat.st_ctime_ns,
            db_stat.st_size,
        )
        directory = resolved.parent
        for model, filename in ((CatalogMetadata, "catalog_meta.json"), (AssetManifest, "assets_manifest.json")):
            path = _module_file(directory, [filename])
            if path is None:
                raise ValueError(f"missing or unsafe {filename}")
            stat_result = path.stat()
            _read_model(
                model,
                path,
                stat_result.st_dev,
                stat_result.st_ino,
                stat_result.st_mtime_ns,
                stat_result.st_size,
            )
        return resolved
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as error:
        raise SongCatalogError(f"Invalid installed songs bundle at {live_db.parent}: {error}") from error


def _songs_directory() -> pathlib.Path | None:
    database = get_live_db_path()
    return database.parent if database is not None else None


def get_beatmap_path(filename: str) -> pathlib.Path | None:
    parts = _relative_parts(filename)
    if parts is None:
        return None
    for root in _layer_roots():
        songs = root / "songs"
        if songs.is_symlink() or not songs.is_dir():
            continue
        path = _module_file(songs, ["beatmaps", *parts])
        if path is not None and path.is_relative_to(songs / "beatmaps"):
            return path
    return None


@functools.lru_cache(maxsize=8)
def _read_model[Model: pydantic.BaseModel](
    model: type[Model], path: pathlib.Path, device: int, inode: int, modified_ns: int, size: int
) -> Model:
    return model.model_validate_json(path.read_bytes())


def _load_model[Model: pydantic.BaseModel](model: type[Model], filename: str) -> Model | None:
    songs = _songs_directory()
    if songs is None:
        return None
    return _load_file_model(model, _module_file(songs, [filename]))


def _load_file_model[Model: pydantic.BaseModel](model: type[Model], path: pathlib.Path | None) -> Model | None:
    if path is None:
        return None
    try:
        path = path.resolve(strict=True)
        stat = path.stat()
        return _read_model(model, path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError):
        return None


def _module_file(root: pathlib.Path, parts: list[str]) -> pathlib.Path | None:
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            return None
    return _contained_file(root, parts)


def get_official_preview(virtual_path: str) -> OfficialPreview | None:
    """Resolve a manifest image confined to the installed previews images directory."""
    virtual_path = virtual_path.removeprefix("external/")
    prefix = "assets/image/live/"
    if _relative_parts(virtual_path) is None:
        return None
    if virtual_path.startswith("en/" + prefix):
        keys = [virtual_path, prefix + "en/" + virtual_path.removeprefix("en/" + prefix)]
    elif virtual_path.startswith(prefix + "en/"):
        keys = [virtual_path, "en/" + prefix + virtual_path.removeprefix(prefix + "en/")]
    elif virtual_path.startswith(prefix):
        keys = [virtual_path]
    else:
        return None
    return _preview_for_keys(keys)


@functools.lru_cache(maxsize=512)
def _verified_preview(
    path: pathlib.Path, device: int, inode: int, modified_ns: int, changed_ns: int, size: int, expected: str
) -> bool:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def _preview_for_keys(keys: list[str]) -> OfficialPreview | None:
    for root in preview_roots():
        manifest = _load_file_model(_OfficialPreviewManifest, _module_file(root, ["manifest.json"]))
        for key in keys:
            item = manifest.items.get(key) if manifest is not None else None
            if item is None or not item.file.startswith("images/") or (parts := _relative_parts(item.file)) is None:
                continue
            path = _module_file(root, parts)
            try:
                if path is not None:
                    stat = path.stat()
                    if stat.st_size == item.size and _verified_preview(
                        path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, item.sha256
                    ):
                        return OfficialPreview(path, item.content_type)
            except OSError:
                pass
    return None


def get_official_audio_index_entry(virtual_path: str) -> OfficialAudioIndexEntry | None:
    """Look up an official sound in the validated ZIP member index."""
    if not virtual_path.startswith("assets/sound/") or _relative_parts(virtual_path) is None:
        return None
    songs = _songs_directory()
    base = config.get_base_assets_directory()
    directories = [songs, base.resolve() / "songs" if base is not None else None]
    for directory in directories:
        if directory is None or directory.is_symlink() or not directory.is_dir():
            continue
        path = _module_file(directory, ["official_audio_index.json"])
        if path is not None:
            index = _load_file_model(_OfficialAudioIndex, path)
            return index.entries.get(virtual_path) if index is not None else None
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
    path = _module_file(songs, parts)
    if (
        path is not None
        and path.is_relative_to(songs / parts[0])
        and _public_parts(list(path.relative_to(songs).parts[1:]))
    ):
        return path
    return None


def resolve_public_file(rel_path: str) -> pathlib.Path | None:
    parts = _relative_parts(rel_path)
    if parts is None or parts[0] != "songs":
        return None
    songs = _songs_directory()
    if songs is None:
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

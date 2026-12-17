"""Read the installed static songs module and resolve its client files."""

import dataclasses
import functools
import hashlib
import os
import pathlib
import re
import urllib.parse

import fastapi
import pydantic

from . import random_chart
from ..config import config

from typing import Annotated, Literal

_PRIVATE_NAMES = {"beatmaps", "catalog_meta.json", "assets_manifest.json", "manifest.json", "official_audio_index.json"}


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


def _static_assets_root() -> pathlib.Path | None:
    directory = config.get_static_assets_directory()
    if directory is None:
        return None
    try:
        return directory.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None


def get_live_db_path() -> pathlib.Path | None:
    root = _static_assets_root()
    if root is None:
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
    return _load_file_model(model, _contained_file(songs, [filename]))


def _load_file_model[Model: pydantic.BaseModel](model: type[Model], path: pathlib.Path | None) -> Model | None:
    if path is None:
        return None
    try:
        stat = path.stat()
        return _read_model(model, path, stat.st_mtime_ns, stat.st_size)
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
    if virtual_path.startswith("en/" + prefix):
        virtual_path = prefix + "en/" + virtual_path.removeprefix("en/" + prefix)
    if not virtual_path.startswith(prefix) or _relative_parts(virtual_path) is None:
        return None
    root = _static_assets_root()
    if root is None:
        return None
    manifest = _load_file_model(_OfficialPreviewManifest, _module_file(root, ["previews", "manifest.json"]))
    item = manifest.items.get(virtual_path) if manifest is not None else None
    if item is None or not item.file.startswith("images/") or (parts := _relative_parts(item.file)) is None:
        return None
    path = _module_file(root, ["previews", *parts])
    if path is None:
        return None
    try:
        if path.stat().st_size == item.size:
            return OfficialPreview(path, item.content_type)
    except OSError:
        pass
    return None


def get_official_audio_index_entry(virtual_path: str) -> OfficialAudioIndexEntry | None:
    """Look up an official sound in the validated ZIP member index."""
    if not virtual_path.startswith("assets/sound/") or _relative_parts(virtual_path) is None:
        return None
    root = _static_assets_root()
    if root is None:
        return None
    index = _load_file_model(_OfficialAudioIndex, _module_file(root, ["songs", "official_audio_index.json"]))
    return index.entries.get(virtual_path) if index is not None else None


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

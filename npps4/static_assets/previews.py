"""Disposable overlay previews and cached, verified layered manifest lookup."""

import collections.abc
import dataclasses
import fcntl
import functools
import hashlib
import io
import json
import os
import pathlib
import re
import sqlite3
import stat
import tempfile
import threading

import PIL.Image
import PIL.ImageOps

from . import overlay_store
from ..config import config

from typing import Any

VARIANT_LIMITS = {"thumb": 200, "medium": 512, "full": None}
_WEBP_MAX_DIMENSION = 16383
_IMAGE_FORMATS = frozenset(("PNG", "JPEG", "WEBP"))
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_BUILD_LOCK = threading.RLock()
_MANIFEST_LOCK = threading.RLock()
_VERIFIED_LOCK = threading.RLock()


@dataclasses.dataclass(frozen=True)
class ResolvedPreview:
    path: pathlib.Path
    content_type: str
    sha256: str
    size: int
    source: str


def _relative_parts(name: str) -> list[str] | None:
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts) or re.search(r"[\\:\x00-\x1f\x7f]", name):
        return None
    return parts


def _safe_path(root: pathlib.Path, name: str) -> pathlib.Path | None:
    parts = _relative_parts(name)
    if parts is None or root.is_symlink():
        return None
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            return None
    try:
        resolved_root = root.resolve(strict=True)
        resolved = path.resolve(strict=True)
        return resolved if resolved.is_relative_to(resolved_root) and resolved.is_file() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _atomic_write(path: pathlib.Path, content: bytes) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError(f"Symlink in staged previews: {path}")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".preview-", delete=False) as stream:
        temporary = pathlib.Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def validate_image_bytes(content: bytes) -> None:
    """Verify an image decodes cleanly for preview generation without writing files."""
    try:
        with PIL.Image.open(io.BytesIO(content)) as original:
            if original.format not in _IMAGE_FORMATS:
                raise ValueError("Unsupported preview image format")
            image = PIL.ImageOps.exif_transpose(original)
            image = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
            image.load()
    except (PIL.Image.DecompressionBombError, OSError, SyntaxError, ValueError) as error:
        if isinstance(error, ValueError):
            raise
        raise ValueError(f"Invalid image data: {error}") from error


class PreviewWriter:
    """Encode exactly the same three WebP variants as the release pipeline."""

    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = pathlib.Path(directory)
        self.converted: dict[str, dict[str, Any]] = {}
        self.files: set[str] = set()

    def _store(self, content: bytes, width: int, height: int) -> dict[str, Any]:
        digest = hashlib.sha256(content).hexdigest()
        name = f"images/{digest[:2]}/{digest}.webp"
        image_directory = self.directory / "images"
        target_directory = image_directory / digest[:2]
        if any(path.is_symlink() for path in (self.directory, image_directory, target_directory)):
            raise ValueError("Symlink in staged preview images")
        target_directory.mkdir(parents=True, exist_ok=True)
        target = target_directory / f"{digest}.webp"
        if target.is_symlink():
            raise ValueError("Symlink in staged preview images")
        if target.exists():
            if target.read_bytes() != content:
                raise ValueError(f"Conflicting preview blob: {target}")
        else:
            _atomic_write(target, content)
        self.files.add(name)
        return {
            "file": name,
            "content_type": "image/webp",
            "size": len(content),
            "sha256": digest,
            "width": width,
            "height": height,
        }

    def image(self, content: bytes) -> dict[str, Any]:
        digest = hashlib.sha256(content).hexdigest()
        if digest in self.converted:
            return self.converted[digest]
        with PIL.Image.open(io.BytesIO(content)) as original:
            if original.format not in _IMAGE_FORMATS:
                raise ValueError("Unsupported preview image format")
            preserve_webp = (
                original.format == "WEBP"
                and original.getexif().get(274, 1) == 1
                and not getattr(original, "is_animated", False)
            )
            image = PIL.ImageOps.exif_transpose(original)
            image = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
            variants: dict[str, dict[str, Any]] = {}
            sizes: dict[tuple[int, int], dict[str, Any]] = {}
            for name, limit in VARIANT_LIMITS.items():
                scaled = image.copy()
                if limit is not None:
                    scaled.thumbnail((limit, limit), PIL.Image.Resampling.LANCZOS)
                if max(scaled.size) > _WEBP_MAX_DIMENSION:
                    scaled.thumbnail((_WEBP_MAX_DIMENSION, _WEBP_MAX_DIMENSION), PIL.Image.Resampling.LANCZOS)
                if scaled.size not in sizes:
                    if preserve_webp and scaled.size == original.size:
                        encoded = content
                    else:
                        output = io.BytesIO()
                        scaled.save(output, format="WEBP", quality=80, method=4)
                        encoded = output.getvalue()
                    sizes[scaled.size] = self._store(encoded, *scaled.size)
                variants[name] = sizes[scaled.size]
        entry = {**variants["full"], "variants": variants}
        self.converted[digest] = entry
        return entry


def _asset_digest(value: Any, assets: dict[str, Any], refs: set[str]) -> str | None:
    if isinstance(value, dict):
        value = value.get("sha256", value.get("digest", value.get("blob")))
    if isinstance(value, str) and value in assets:
        return _asset_digest(assets[value], {}, refs)
    if isinstance(value, str) and _SHA256.fullmatch(value):
        if value not in refs:
            raise ValueError(f"Preview source is not declared in blob_refs: {value}")
        return value
    return None


def _add_image(
    items: dict[str, Any],
    writer: PreviewWriter,
    read_blob: collections.abc.Callable[[str], bytes | None],
    path: str,
    digest: str | None,
) -> None:
    if digest is None:
        return
    if _relative_parts(path) is None:
        raise ValueError(f"Invalid virtual preview path: {path}")
    content = read_blob(digest)
    if content is None or hashlib.sha256(content).hexdigest() != digest:
        raise ValueError(f"Missing or corrupt preview source: {digest}")
    image = writer.image(content)
    if path in items and items[path] != image:
        raise ValueError(f"Conflicting preview overrides: {path}")
    items[path] = image


def _entry_assets(payload: dict[str, Any]) -> dict[str, Any]:
    assets: dict[str, Any] = {}
    for key in ("assets", "blobs", "asset_blobs"):
        value = payload.get(key)
        if isinstance(value, dict):
            assets.update(value)
    return assets


def _collect_entry(
    entry: dict[str, Any],
    items: dict[str, Any],
    writer: PreviewWriter,
    read_blob: collections.abc.Callable[[str], bytes | None],
) -> None:
    payload = entry["payload"]
    if not isinstance(payload, dict):
        return
    document = payload.get("document", payload)
    if not isinstance(document, dict):
        return
    assets = _entry_assets(payload) | _entry_assets(document)
    refs = set(entry["blob_refs"])
    domain, kind, identity = entry["domain"], entry["kind"], entry["entry_key"]
    overrides = document.get("asset_overrides", {})
    if isinstance(overrides, dict):
        for virtual, value in sorted(overrides.items()):
            virtual = virtual.removeprefix("external/")
            if not virtual.startswith(("assets/image/", "en/assets/image/")) or not virtual.lower().endswith(
                (".png", ".jpg", ".jpeg", ".webp")
            ):
                continue
            digest = _asset_digest(value, assets, refs)
            if digest is None:
                raise ValueError(f"Missing blob mapping for preview asset: {virtual}")
            _add_image(items, writer, read_blob, virtual, digest)
    if domain == "units" and kind == "custom":
        art = document.get("art", {})
        frames = document.get("frames", {})
        if not isinstance(art, dict) or not isinstance(frames, dict):
            raise ValueError("Invalid custom unit artwork")
        for slot, value in sorted(art.items()):
            source = _asset_digest(value, assets, refs)
            if source is None:
                raise ValueError(f"Missing custom unit artwork: {slot}")
            _add_image(items, writer, read_blob, f"units/custom/{identity}/assets/{slot}.png", source)
            frame = frames.get(slot, {})
            if isinstance(frame, dict) and frame.get("mode") == "crop":
                rendered = _asset_digest(frame.get("rendered"), assets, refs)
                if rendered is None:
                    raise ValueError(f"Missing rendered crop: {slot}")
                _add_image(items, writer, read_blob, f"units/custom/{identity}/assets/{slot}-crop.png", rendered)
                source = rendered
            _add_image(items, writer, read_blob, f"assets/image/units/custom/{identity}/{slot}.png", source)
    if domain == "events" and kind in ("event", "definition", "custom"):
        artwork = document.get("art", document.get("artwork", {}))
        if not isinstance(artwork, dict):
            artwork = {}
        for role in ("banner", "background"):
            value = artwork.get(role, document.get(role, assets.get(f"{role}.png", assets.get(role))))
            digest = _asset_digest(value, assets, refs)
            _add_image(items, writer, read_blob, f"events/definitions/{identity}/assets/{role}.png", digest)


def _official_aliases(base_dir: pathlib.Path | None, items: dict[str, Any]) -> None:
    if base_dir is None or not items:
        return
    database = base_dir / "units" / "unit_catalog.sqlite"
    if database.is_symlink() or not database.is_file():
        return
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(units)")}
        if "native_json" in columns:
            rows = (
                (row["unit_id"], json.loads(row["native_json"]))
                for row in connection.execute("SELECT unit_id, native_json FROM units WHERE is_custom=0")
            )
        else:
            rows = ((row["unit_id"], dict(row)) for row in connection.execute("SELECT * FROM units"))
        for identity, native in rows:
            normal = str(native.get("normal_icon_asset") or "").removeprefix("external/")
            maximum = str(native.get("rank_max_icon_asset") or "").removeprefix("external/")
            rank_two = native.get("rank_min") == 2
            shared_card = native.get("normal_card_id") is not None and native.get("normal_card_id") == native.get(
                "rank_max_card_id"
            )
            aliases = {
                "avatar": maximum if rank_two else normal,
                "avatar_normal": maximum if rank_two or shared_card else normal,
                "avatar_rank_max": maximum,
            }
            for role, virtual in aliases.items():
                if virtual in items:
                    items[f"units/official/{identity}/{role}.png"] = items[virtual]
    finally:
        connection.close()


def _prune_images(directory: pathlib.Path, referenced: set[str]) -> None:
    images = directory / "images"
    if images.is_symlink():
        raise ValueError("Symlink in staged preview images")
    if not images.exists():
        return
    for root, directories, files in os.walk(images, topdown=False, followlinks=False):
        parent = pathlib.Path(root)
        for name in files:
            path = parent / name
            if path.is_symlink():
                raise ValueError("Symlink in staged preview images")
            if path.relative_to(directory).as_posix() not in referenced:
                path.unlink()
        for name in directories:
            path = parent / name
            if path.is_symlink():
                raise ValueError("Symlink in staged preview images")
            if not any(path.iterdir()):
                path.rmdir()


def _rebuild(
    store: overlay_store.OverlayStore, base_dir: pathlib.Path | None, compiled_dir: pathlib.Path
) -> pathlib.Path:
    directory = compiled_dir / "staged-previews"
    if directory.is_symlink():
        raise ValueError("Staged previews directory must not be a symlink")
    directory.mkdir(parents=True, exist_ok=True)
    for root, directories, files in os.walk(directory, followlinks=False):
        if any((pathlib.Path(root) / name).is_symlink() for name in directories + files):
            raise ValueError("Symlink in staged previews")
    writer = PreviewWriter(directory)
    items: dict[str, Any] = {}
    with store.preview_sources() as (revision, entries, read_blob):
        for entry in entries:
            _collect_entry(entry, items, writer, read_blob)
    _official_aliases(base_dir, items)
    manifest = {"schema_version": 1, "variant_schema_version": 2, "items": items}
    _atomic_write(
        directory / "manifest.json",
        (json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode(),
    )
    marker = {"revision": revision, "database": _database_identity(store), "base_catalog": _base_identity(base_dir)}
    _atomic_write(directory / ".revision", json.dumps(marker, sort_keys=True).encode())
    _prune_images(directory, writer.files)
    return directory


def _check_compiled_dir(compiled_dir: pathlib.Path) -> pathlib.Path:
    path = pathlib.Path(compiled_dir)
    if path.is_symlink():
        raise ValueError(f"Compiled directory must not be a symlink: {path}")
    return path


def rebuild_staged_previews(
    store: overlay_store.OverlayStore, base_dir: pathlib.Path | None, compiled_dir: pathlib.Path
) -> pathlib.Path:
    compiled_dir = _check_compiled_dir(compiled_dir)
    compiled_dir.mkdir(parents=True, exist_ok=True)
    with _BUILD_LOCK:
        lock_path = compiled_dir / ".staged-previews.lock"
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(lock_path, flags, 0o600)
        except OSError as error:
            raise ValueError(f"Cannot safely open staged preview lock: {error}") from error
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("Staged preview lock must be a regular file")
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                return _rebuild(store, pathlib.Path(base_dir) if base_dir is not None else None, compiled_dir)
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _database_identity(store: overlay_store.OverlayStore) -> list[int] | None:
    if store.db_path.is_symlink():
        raise ValueError("Overlay database must not be a symlink")
    try:
        stat = store.db_path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size]
    except FileNotFoundError:
        return None


def _base_identity(base_dir: pathlib.Path | None) -> list[int] | None:
    if base_dir is None:
        return None
    try:
        stat = (base_dir / "units" / "unit_catalog.sqlite").stat()
        return [stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size]
    except FileNotFoundError:
        return None


def ensure_staged_previews(
    store: overlay_store.OverlayStore, base_dir: pathlib.Path | None, compiled_dir: pathlib.Path
) -> pathlib.Path:
    compiled_dir = _check_compiled_dir(compiled_dir)
    directory = compiled_dir / "staged-previews"
    if directory.is_symlink():
        raise ValueError("Staged previews directory must not be a symlink")
    try:
        revision_path, manifest_path = directory / ".revision", directory / "manifest.json"
        if revision_path.is_symlink() or manifest_path.is_symlink():
            raise ValueError("Symlink in staged previews")
        marker = json.loads(revision_path.read_bytes())
        if (
            isinstance(marker, dict)
            and manifest_path.is_file()
            and marker.get("revision") == store.get_meta("staged_revision")
            and marker.get("database") == _database_identity(store)
            and marker.get("base_catalog") == _base_identity(base_dir)
        ):
            return directory
    except (OSError, ValueError):
        pass
    return rebuild_staged_previews(store, base_dir, compiled_dir)


@functools.lru_cache(maxsize=8)
def _manifest(path: pathlib.Path, device: int, inode: int, modified_ns: int, size: int) -> dict[str, Any]:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("items"), dict):
        raise ValueError(f"Invalid preview manifest: {path}")
    return value["items"]


@functools.lru_cache(maxsize=2048)
def _verified(
    path: pathlib.Path, device: int, inode: int, modified_ns: int, changed_ns: int, size: int, expected: str
) -> bool:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def _keys(virtual_path: str) -> list[str]:
    prefix = "assets/image/live/"
    keys = [virtual_path]
    if virtual_path.startswith("en/" + prefix):
        keys.append(prefix + "en/" + virtual_path.removeprefix("en/" + prefix))
    elif virtual_path.startswith(prefix + "en/"):
        keys.append("en/" + prefix + virtual_path.removeprefix(prefix + "en/"))
    return keys


class PreviewResolver:
    def __init__(
        self,
        *,
        base_dir: pathlib.Path | None = None,
        compiled_dir: pathlib.Path | None = None,
        store: overlay_store.OverlayStore | None = None,
    ) -> None:
        self.base_dir = pathlib.Path(base_dir) if base_dir is not None else config.get_base_assets_directory()
        self.compiled_dir = (
            pathlib.Path(compiled_dir) if compiled_dir is not None else config.get_compiled_assets_directory()
        )
        self.store = store
        if self.store is None and base_dir is None and compiled_dir is None:
            self.store = overlay_store.OverlayStore(base_dir=self.base_dir)

    def resolve(self, virtual_path: str, variant: str = "full") -> ResolvedPreview | None:
        if variant not in VARIANT_LIMITS:
            raise ValueError("Unknown preview variant")
        virtual_path = virtual_path.removeprefix("external/")
        if _relative_parts(virtual_path) is None:
            return None
        compiled_dir = _check_compiled_dir(self.compiled_dir)
        staged = compiled_dir / "staged-previews"
        if self.store is not None and (staged.exists() or self.store.get_meta("staged_revision") > 0):
            ensure_staged_previews(self.store, self.base_dir, compiled_dir)
        roots = [(staged, "staged-previews"), (compiled_dir / "current" / "previews", "compiled-previews")]
        if self.base_dir is not None:
            roots.append((self.base_dir / "previews", "base-previews"))
        for root, source in roots:
            manifest_path = _safe_path(root, "manifest.json")
            if manifest_path is None:
                continue
            try:
                stat = manifest_path.stat()
                with _MANIFEST_LOCK:
                    items = _manifest(manifest_path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
                for key in _keys(virtual_path):
                    item = items.get(key)
                    if not isinstance(item, dict):
                        continue
                    variants = item.get("variants")
                    if isinstance(variants, dict):
                        item = variants.get(variant)
                    if not isinstance(item, dict):
                        continue
                    name, digest, size, content_type = (
                        item.get("file"),
                        item.get("sha256"),
                        item.get("size"),
                        item.get("content_type"),
                    )
                    if (
                        not isinstance(name, str)
                        or not name.startswith("images/")
                        or not isinstance(digest, str)
                        or not _SHA256.fullmatch(digest)
                        or type(size) is not int
                        or size < 0
                        or content_type not in ("image/webp", "image/png", "image/jpeg")
                    ):
                        continue
                    path = _safe_path(root, name)
                    if path is None:
                        continue
                    stat = path.stat()
                    if stat.st_size != size:
                        continue
                    with _VERIFIED_LOCK:
                        verified = _verified(
                            path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, digest
                        )
                    if verified:
                        return ResolvedPreview(path, content_type, digest, size, source)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                continue
        return None


def resolve_preview(virtual_path: str, variant: str = "full") -> ResolvedPreview | None:
    base_dir = config.get_base_assets_directory()
    store = overlay_store.OverlayStore(base_dir=base_dir)
    return PreviewResolver(base_dir=base_dir, compiled_dir=config.get_compiled_assets_directory(), store=store).resolve(
        virtual_path, variant
    )


def clear_caches() -> None:
    with _MANIFEST_LOCK:
        _manifest.cache_clear()
    with _VERIFIED_LOCK:
        _verified.cache_clear()

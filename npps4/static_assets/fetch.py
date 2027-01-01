"""Install verified immutable resource and web releases."""

import argparse
import collections.abc
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import unicodedata
import urllib.parse
import uuid
import zipfile

import Cryptodome.PublicKey.RSA
import httpx
import pydantic_settings

from ..config import data

from typing import Any

_MODULES = ("units", "items", "songs", "events", "previews")
_DATABASES = (
    "units/unit.db_",
    "units/unit_catalog.sqlite",
    "items/item.db_",
    "songs/live.db_",
    "events/event_catalog.sqlite",
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE = re.compile(r"images/([0-9a-f]{2})/([0-9a-f]{64})\.webp")
_SHARD = re.compile(r"previews-shard-[0-9]{3}\.zip")
_ROOT_DIR = pathlib.Path(__file__).resolve().parents[2]


def _safe_name(name: str) -> str:
    if (
        not name
        or "\\" in name
        or name.startswith("/")
        or any(part in ("", ".", "..") for part in name.split("/"))
        or re.match(r"^[A-Za-z]:", name)
        or any(unicodedata.category(character) == "Cc" for character in name)
    ):
        raise ValueError(f"Unsafe path: {name!r}")
    return name


def _asset_name(name: str) -> str:
    _safe_name(name)
    if "/" in name:
        raise ValueError(f"Unsafe asset filename: {name!r}")
    return name


def _validate_tag(tag: str) -> None:
    _asset_name(tag)
    if ".." in tag or tag.startswith(".staging-"):
        raise ValueError(f"Unsafe release tag: {tag!r}")


def _sha256_file(path: pathlib.Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _read_checksums(path: pathlib.Path) -> dict[str, str]:
    checksums: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        if not match:
            raise ValueError("Invalid SHA256SUMS entry")
        name = _asset_name(match.group(2))
        if name in checksums:
            raise ValueError(f"Duplicate checksum: {name}")
        checksums[name] = match.group(1).lower()
    if not checksums:
        raise ValueError("SHA256SUMS is empty")
    return checksums


class ReleaseSource:
    def __init__(
        self,
        directory: pathlib.Path | None,
        repo: str | None,
        tag: str,
        downloads: pathlib.Path,
        client: httpx.Client | None = None,
    ) -> None:
        self.directory = directory
        self.downloads = downloads
        self.client = client
        self.assets: dict[str, str] = {}
        self.direct_zip: str | None = None
        if directory is not None:
            if directory.is_symlink():
                raise ValueError("Release source cannot be a symlink")
            if directory.is_file() and directory.suffix.lower() == ".zip":
                self.direct_zip = directory.name
                self.directory = directory.parent
            elif not directory.is_dir():
                raise ValueError(f"Release source is not a directory or ZIP: {directory}")
            return

        repository = repo or os.environ.get("GITHUB_REPOSITORY", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or any(
            part in (".", "..") for part in repository.split("/")
        ):
            raise ValueError("Set --repo to a full repository slug or set GITHUB_REPOSITORY")
        if self.client is None:
            raise ValueError("An HTTP client is required for release downloads")
        api_url = f"https://api.github.com/repos/{repository}/releases/tags/{urllib.parse.quote(tag, safe='')}"
        response = self.client.get(api_url, headers=self._headers("application/vnd.github+json"))
        response.raise_for_status()
        release = response.json()
        if not isinstance(release, dict) or not isinstance(release.get("assets"), list):
            raise ValueError("Invalid GitHub release response")
        for asset in release["assets"]:
            if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
                raise ValueError("Invalid GitHub release asset")
            name = _asset_name(asset["name"])
            url = asset.get("url")
            if name in self.assets or not isinstance(url, str):
                raise ValueError(f"Invalid or duplicate GitHub release asset: {name}")
            parsed_url = urllib.parse.urlsplit(url)
            if parsed_url.scheme != "https" or parsed_url.netloc.lower() != "api.github.com":
                raise ValueError(f"Invalid GitHub release asset URL: {name}")
            self.assets[name] = url

    def _headers(self, accept: str) -> dict[str, str]:
        headers = {"Accept": accept}
        token = os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def names(self) -> set[str]:
        if self.directory is None:
            return set(self.assets)
        if self.direct_zip:
            return {
                name
                for name in (self.direct_zip, "SHA256SUMS", "manifest.json")
                if (self.directory / name).exists() or (self.directory / name).is_symlink()
            }
        return {entry.name for entry in self.directory.iterdir()}

    def get(self, name: str) -> pathlib.Path:
        _asset_name(name)
        if self.directory is not None:
            path = self.directory / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Missing or unsafe release asset: {name}")
            return path
        if name not in self.assets or self.client is None:
            raise ValueError(f"Missing release asset: {name}")
        destination = self.downloads / name
        if not destination.exists():
            with self.client.stream(
                "GET", self.assets[name], headers=self._headers("application/octet-stream")
            ) as response:
                response.raise_for_status()
                with destination.open("xb") as output:
                    for chunk in response.iter_bytes():
                        output.write(chunk)
        return destination


def _verify_checksums(source: ReleaseSource, required: set[str]) -> dict[str, str]:
    checksums = _read_checksums(source.get("SHA256SUMS"))
    missing = required - checksums.keys()
    if missing:
        raise ValueError(f"SHA256SUMS is missing: {', '.join(sorted(missing))}")
    for name, digest in checksums.items():
        if _sha256_file(source.get(name)) != digest:
            raise ValueError(f"SHA-256 mismatch: {name}")
    return checksums


def _manifest_record(record: object, expected_name: str | None = None) -> tuple[str, int, str]:
    if not isinstance(record, dict):
        raise ValueError("Invalid manifest asset record")
    name, size, digest = record.get("bundle"), record.get("size"), record.get("sha256")
    if not isinstance(name, str) or (expected_name is not None and name != expected_name):
        raise ValueError(f"Invalid manifest bundle: {name!r}")
    _asset_name(name)
    if type(size) is not int or size < 0 or not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ValueError(f"Invalid size or SHA-256 for {name}")
    return name, size, digest


def _resource_manifest(source: ReleaseSource, tag: str) -> tuple[dict[str, Any], list[tuple[str, str, dict[str, Any]]]]:
    checksums = _read_checksums(source.get("SHA256SUMS"))
    if "manifest.json" not in checksums or _sha256_file(source.get("manifest.json")) != checksums["manifest.json"]:
        raise ValueError("Missing or incorrect manifest.json checksum")
    manifest = json.loads(source.get("manifest.json").read_bytes())
    if not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int:
        raise ValueError("Invalid resource manifest")
    if manifest["schema_version"] != 2 or manifest.get("release_tag") != tag:
        raise ValueError("Resource manifest schema or release tag mismatch")
    modules = manifest.get("modules")
    if not isinstance(modules, dict) or not all(module in modules for module in _MODULES):
        raise ValueError("Resource manifest is missing required modules")
    archives: list[tuple[str, str, dict[str, Any]]] = []
    for module in _MODULES:
        record = modules[module]
        name, _, _ = _manifest_record(record, f"{module}-bundle.zip")
        archives.append((module, name, record))
    shards = modules["previews"].get("shards")
    if not isinstance(shards, list):
        raise ValueError("Invalid preview shard list")
    for shard in shards:
        name, _, _ = _manifest_record(shard)
        if not _SHARD.fullmatch(name) or not isinstance(shard.get("files"), list):
            raise ValueError(f"Invalid preview shard: {name}")
        archives.append(("previews", name, shard))
    names = [name for _, name, _ in archives]
    if len(set(names)) != len(names):
        raise ValueError("Duplicate manifest bundle")
    _verify_checksums(source, {"manifest.json", *names})
    for _, name, record in archives:
        _, size, digest = _manifest_record(record)
        path = source.get(name)
        if path.stat().st_size != size or checksums[name] != digest:
            raise ValueError(f"Manifest size or SHA-256 mismatch: {name}")
    return manifest, archives


def _prepare_destination(destination: pathlib.Path) -> pathlib.Path:
    if destination.is_symlink():
        raise ValueError(f"Cache destination cannot be a symlink: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination = destination.parent.resolve(strict=True) / destination.name
    if destination.is_symlink():
        raise ValueError(f"Cache destination cannot be a symlink: {destination}")
    destination.mkdir(exist_ok=True)
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError(f"Invalid cache destination: {destination}")
    return destination.resolve(strict=True)


def _cache_releases(destination: pathlib.Path, *, create: bool = False) -> pathlib.Path:
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError(f"Invalid cache destination: {destination}")
    releases = destination / "releases"
    if releases.is_symlink():
        raise ValueError(f"Releases directory cannot be a symlink: {releases}")
    if create:
        releases.mkdir(exist_ok=True)
    if releases.exists():
        if releases.is_symlink() or not releases.is_dir() or releases.resolve().parent != destination.resolve():
            raise ValueError(f"Invalid releases directory: {releases}")
    return releases


def _validate_release_entry(destination: pathlib.Path, entry: pathlib.Path, *, must_exist: bool = False) -> None:
    releases = _cache_releases(destination)
    if not releases.is_dir() or entry.parent.resolve() != releases.resolve() or entry.is_symlink():
        raise ValueError(f"Unsafe release entry: {entry}")
    if must_exist and (not entry.is_dir() or entry.resolve().parent != releases.resolve()):
        raise ValueError(f"Invalid release directory: {entry}")


def _validate_tree(root: pathlib.Path) -> None:
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Unsafe directory: {root}")
    resolved_root = root.resolve(strict=True)

    def fail(error: OSError) -> None:
        raise error

    for directory, names, filenames in os.walk(root, followlinks=False, onerror=fail):
        parent = pathlib.Path(directory)
        if parent.is_symlink() or not parent.resolve().is_relative_to(resolved_root):
            raise ValueError(f"Unsafe release directory: {parent}")
        for name in (*names, *filenames):
            entry = parent / name
            if entry.is_symlink():
                raise ValueError(f"Symlink inside release directory: {entry}")


@contextlib.contextmanager
def _cache_lock(destination: pathlib.Path) -> collections.abc.Iterator[None]:
    lock_path = destination / ".fetch.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Cache lock cannot be a symlink: {lock_path}") from error
        raise
    try:
        locked_file = os.fstat(descriptor)
        if not stat.S_ISREG(locked_file.st_mode):
            raise ValueError(f"Cache lock is not a regular file: {lock_path}")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            current_file = lock_path.stat(follow_symlinks=False)
            if not stat.S_ISREG(current_file.st_mode) or (current_file.st_dev, current_file.st_ino) != (
                locked_file.st_dev,
                locked_file.st_ino,
            ):
                raise ValueError(f"Cache lock changed while waiting: {lock_path}")
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _pointer_target(destination: pathlib.Path, name: str) -> pathlib.Path | None:
    pointer = destination / name
    if not pointer.is_symlink():
        if pointer.exists():
            raise ValueError(f"Release pointer is not a symlink: {pointer}")
        return None
    try:
        target = pointer.resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f"Release pointer is broken: {pointer}") from None
    releases = _cache_releases(destination)
    if target.parent != releases.resolve() or not target.is_dir():
        raise ValueError(f"Release pointer is outside releases: {pointer}")
    _validate_release_entry(destination, target, must_exist=True)
    return target


def _prior_releases(destination: pathlib.Path) -> list[pathlib.Path]:
    targets = [_pointer_target(destination, name) for name in ("current", ".previous-1")]
    return list(dict.fromkeys(target for target in targets if target is not None))


def _reuse_roots(destination: pathlib.Path, prior: list[pathlib.Path]) -> list[pathlib.Path]:
    releases = _cache_releases(destination)
    _validate_tree(releases)
    retained = sorted(
        (
            path.resolve()
            for path in releases.iterdir()
            if path.is_dir() and not path.is_symlink() and not path.name.startswith(".staging-")
        ),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    return list(dict.fromkeys([*prior, *retained]))


def _cached_image(root: pathlib.Path, relative: str, size: int, digest: str) -> pathlib.Path | None:
    path = root / "previews" / relative
    cursor = root
    for part in (path.relative_to(root)).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None
    if path.is_file() and path.stat().st_size == size and _sha256_file(path) == digest:
        return path
    return None


def _write_zip_file(
    archive: zipfile.ZipFile,
    member: zipfile.ZipInfo,
    target: pathlib.Path,
    image_digest: str | None,
    cached: pathlib.Path | None,
) -> None:
    digest = hashlib.sha256()
    with archive.open(member) as source:
        if cached is not None:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
        else:
            with target.open("xb") as output:
                while chunk := source.read(1024 * 1024):
                    output.write(chunk)
                    if image_digest:
                        digest.update(chunk)
    if image_digest and digest.hexdigest() != image_digest:
        raise ValueError(f"Preview image digest mismatch: {member.filename}")
    if cached is not None:
        try:
            os.link(cached, target, follow_symlinks=False)
        except OSError:
            with cached.open("rb") as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)


def _extract_zip(
    path: pathlib.Path,
    target: pathlib.Path,
    prior: list[pathlib.Path],
    shard_files: list[str] | None = None,
) -> None:
    seen: set[str] = set()
    files: set[str] = set()
    with zipfile.ZipFile(path) as archive:
        for member in archive.infolist():
            name = member.filename.rstrip("/") if member.is_dir() else member.filename
            _safe_name(name)
            mode = member.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if kind not in (0, stat.S_IFDIR if member.is_dir() else stat.S_IFREG):
                raise ValueError(f"Unsafe ZIP member: {member.filename}")
            if name in seen:
                raise ValueError(f"Duplicate ZIP member: {name}")
            seen.add(name)
            output = target / name
            if member.is_dir():
                output.mkdir(parents=True, exist_ok=True)
                continue
            files.add(name)
            output.parent.mkdir(parents=True, exist_ok=True)
            if output.exists() or output.is_symlink():
                raise ValueError(f"Duplicate extracted file: {name}")
            image = _IMAGE.fullmatch(name) if target.name == "previews" else None
            if image and image.group(1) != image.group(2)[:2]:
                raise ValueError(f"Invalid preview image path: {name}")
            digest = image.group(2) if image else None
            cached = (
                next(
                    (candidate for root in prior if (candidate := _cached_image(root, name, member.file_size, digest))),
                    None,
                )
                if digest
                else None
            )
            _write_zip_file(archive, member, output, digest, cached)
    if shard_files is not None:
        if not all(isinstance(name, str) for name in shard_files):
            raise ValueError("Invalid preview shard filenames")
        expected = {_safe_name(name) for name in shard_files}
        if len(expected) != len(shard_files) or files != expected:
            raise ValueError(f"Preview shard files do not match manifest: {path.name}")
        if not all(_IMAGE.fullmatch(name) for name in expected):
            raise ValueError(f"Invalid preview shard image path: {path.name}")


def _check_databases(root: pathlib.Path) -> None:
    for filename in _DATABASES:
        path = root / filename
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing SQLite database: {filename}")
        try:
            with path.open("rb") as stream:
                if stream.read(16) != b"SQLite format 3\0":
                    raise ValueError(f"Invalid SQLite database: {filename}")
            with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as database:
                result = database.execute("PRAGMA quick_check").fetchall()
            if result != [("ok",)]:
                raise ValueError(f"SQLite quick_check failed: {filename}")
        except sqlite3.Error as error:
            raise ValueError(f"SQLite quick_check failed: {filename}: {error}") from error


def _install_resources(source: ReleaseSource, stage: pathlib.Path, tag: str, prior: list[pathlib.Path]) -> None:
    manifest, archives = _resource_manifest(source, tag)
    for module, name, record in archives:
        target = stage / module
        target.mkdir(exist_ok=True)
        _extract_zip(source.get(name), target, prior, record.get("files") if _SHARD.fullmatch(name) else None)
    previews_manifest = stage / "previews" / "manifest.json"
    if not previews_manifest.is_file():
        raise ValueError("Missing previews/manifest.json")
    preview_data = json.loads(previews_manifest.read_bytes())
    if not isinstance(preview_data, dict) or preview_data.get("shards") != manifest["modules"]["previews"]["shards"]:
        raise ValueError("Preview shard manifest mismatch")
    _check_databases(stage)
    shutil.copyfile(source.get("manifest.json"), stage / "manifest.json")


def _install_web(source: ReleaseSource, stage: pathlib.Path) -> None:
    names = source.names()
    archives = sorted(name for name in names if name.lower().endswith(".zip"))
    if len(archives) != 1:
        raise ValueError("A web release must contain exactly one ZIP")
    _verify_checksums(source, {archives[0]})
    _extract_zip(source.get(archives[0]), stage, [])
    if not (stage / "index.html").is_file():
        raise ValueError("Web release is missing index.html")


def _temporary_pointer(destination: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
    temporary = destination / f".pointer-{uuid.uuid4().hex}"
    temporary.symlink_to(pathlib.Path("releases") / target.name, target_is_directory=True)
    return temporary


def _release_entries(root: pathlib.Path) -> tuple[set[pathlib.Path], dict[pathlib.Path, pathlib.Path]]:
    directories: set[pathlib.Path] = set()
    files: dict[pathlib.Path, pathlib.Path] = {}
    for directory, names, filenames in os.walk(root, followlinks=False):
        parent = pathlib.Path(directory)
        for name in names:
            path = parent / name
            if path.is_symlink():
                raise ValueError(f"Unsafe installed release entry: {path}")
            directories.add(path.relative_to(root))
        for name in filenames:
            path = parent / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Unsafe installed release entry: {path}")
            files[path.relative_to(root)] = path
    return directories, files


def _same_release(stage: pathlib.Path, existing: pathlib.Path) -> bool:
    staged_directories, staged_files = _release_entries(stage)
    installed_directories, installed_files = _release_entries(existing)
    if staged_directories != installed_directories or staged_files.keys() != installed_files.keys():
        return False
    for name, staged in staged_files.items():
        installed = installed_files[name]
        if staged.stat().st_size != installed.stat().st_size:
            return False
        if not os.path.samefile(staged, installed) and _sha256_file(staged) != _sha256_file(installed):
            return False
    return True


def _restore_pointer(destination: pathlib.Path, name: str, target: str | None) -> None:
    pointer = destination / name
    if target is None:
        pointer.unlink(missing_ok=True)
        return
    temporary = destination / f".pointer-{uuid.uuid4().hex}"
    try:
        temporary.symlink_to(target, target_is_directory=True)
        os.replace(temporary, pointer)
    finally:
        temporary.unlink(missing_ok=True)


def _quarantine_old_releases(destination: pathlib.Path, keep: int) -> list[pathlib.Path]:
    releases = _cache_releases(destination)
    _validate_tree(releases)
    protected = set(_prior_releases(destination))
    candidates = sorted(
        (
            path
            for path in releases.iterdir()
            if path.is_dir() and not path.is_symlink() and not path.name.startswith(".staging-")
        ),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    retained = set(protected)
    quarantined: list[tuple[pathlib.Path, pathlib.Path]] = []
    try:
        for path in candidates:
            _validate_release_entry(destination, path, must_exist=True)
            if path.resolve() in protected:
                continue
            if len(retained) < keep:
                retained.add(path.resolve())
                continue
            temporary = destination / f".prune-{uuid.uuid4().hex}"
            os.rename(path, temporary)
            quarantined.append((path, temporary))
    except BaseException:
        for original, temporary in reversed(quarantined):
            _validate_release_entry(destination, original)
            if temporary.is_symlink() or not temporary.is_dir() or temporary.parent.resolve() != destination:
                raise ValueError(f"Unsafe retired release: {temporary}")
            os.rename(temporary, original)
        raise
    return [temporary for _, temporary in quarantined]


def _activate(
    destination: pathlib.Path, tag: str, stage: pathlib.Path, prior: list[pathlib.Path], keep: int
) -> list[pathlib.Path]:
    final = destination / "releases" / tag
    _validate_release_entry(destination, stage, must_exist=True)
    _validate_release_entry(destination, final)
    existing = final.exists() or final.is_symlink()
    if existing:
        if final.is_symlink() or not final.is_dir() or not _same_release(stage, final):
            raise ValueError(f"Installed release differs from release tag: {tag}")
        _validate_release_entry(destination, stage, must_exist=True)
        shutil.rmtree(stage)
        if prior and prior[0] == final.resolve():
            return _quarantine_old_releases(destination, keep)
    current_temp = None
    previous_temp = None
    old_current = os.readlink(destination / "current") if (destination / "current").is_symlink() else None
    old_previous = os.readlink(destination / ".previous-1") if (destination / ".previous-1").is_symlink() else None
    current_changed = False
    previous_changed = False
    moved = False
    try:
        current_temp = _temporary_pointer(destination, final)
        previous_temp = _temporary_pointer(destination, prior[0]) if prior else None
        if not existing:
            _validate_release_entry(destination, stage, must_exist=True)
            _validate_release_entry(destination, final)
            os.rename(stage, final)
            moved = True
        if previous_temp:
            os.replace(previous_temp, destination / ".previous-1")
            previous_changed = True
        os.replace(current_temp, destination / "current")
        current_changed = True
        return _quarantine_old_releases(destination, keep)
    except BaseException:
        if current_changed:
            _restore_pointer(destination, "current", old_current)
        if previous_changed:
            _restore_pointer(destination, ".previous-1", old_previous)
        if moved:
            _validate_release_entry(destination, final, must_exist=True)
            shutil.rmtree(final)
        raise
    finally:
        if current_temp:
            current_temp.unlink(missing_ok=True)
        if previous_temp:
            previous_temp.unlink(missing_ok=True)


def install_release(
    kind: str,
    tag: str,
    destination: pathlib.Path,
    repo: str | None = None,
    from_dir: pathlib.Path | None = None,
    keep: int = 2,
    client: httpx.Client | None = None,
) -> None:
    _validate_tag(tag)
    if kind not in ("resources", "web") or keep < 1:
        raise ValueError("Invalid release kind or retention count")
    if kind == "resources" and from_dir is not None and from_dir.is_file():
        raise ValueError("Resource releases require an asset directory")
    destination = _prepare_destination(destination)
    _cache_releases(destination)
    with _cache_lock(destination):
        releases = _cache_releases(destination, create=True)
        _validate_tree(releases)
        prior = _prior_releases(destination)
        stage = pathlib.Path(tempfile.mkdtemp(prefix=f".staging-{tag}-", dir=releases))
        try:
            _validate_release_entry(destination, stage, must_exist=True)
            with tempfile.TemporaryDirectory(prefix=".downloads-", dir=destination) as downloads:
                client_context = (
                    httpx.Client(follow_redirects=True, timeout=120.0)
                    if client is None and from_dir is None
                    else contextlib.nullcontext(client)
                )
                with client_context as session:
                    source = ReleaseSource(from_dir, repo, tag, pathlib.Path(downloads), session)
                    if kind == "resources":
                        _install_resources(source, stage, tag, _reuse_roots(destination, prior))
                    else:
                        _install_web(source, stage)
            releases = _cache_releases(destination)
            _validate_tree(releases)
            prior = _prior_releases(destination)
            quarantined = _activate(destination, tag, stage, prior, keep)
        finally:
            if stage.exists() or stage.is_symlink():
                _validate_release_entry(destination, stage, must_exist=True)
                shutil.rmtree(stage)
        for path in quarantined:
            try:
                if path.is_symlink() or not path.is_dir() or path.parent.resolve() != destination:
                    raise ValueError(f"Unsafe retired release: {path}")
                _validate_tree(path)
                shutil.rmtree(path)
            except OSError as error:
                print(f"Warning: release installed but retired files could not be removed: {error}", file=sys.stderr)


def validate_config(config_path: pathlib.Path | None = None) -> None:
    path = config_path or pathlib.Path(os.environ.get("NPPS4_CONFIG", "config.toml"))
    with path.open("rb"):
        pass

    class FileConfig(data.ConfigData):
        model_config = pydantic_settings.SettingsConfigDict(toml_file=path)

    configuration = FileConfig()
    key_path = _ROOT_DIR / configuration.main.server_private_key
    password = os.environ.get("NPPS_KEY_PASSWORD") or configuration.main.server_private_key_password or None
    key = Cryptodome.PublicKey.RSA.import_key(key_path.read_bytes(), passphrase=password)
    if not key.has_private():
        raise ValueError("Configured RSA key is not a private key")


def main(argv: collections.abc.Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate configuration or install a release")
    parser.add_argument("--validate-config", nargs="?", const="", metavar="CONFIG")
    subparsers = parser.add_subparsers(dest="kind")
    for kind in ("resources", "web"):
        subparser = subparsers.add_parser(kind)
        subparser.add_argument("--tag", required=True)
        subparser.add_argument("--dest", required=True, type=pathlib.Path)
        subparser.add_argument("--repo")
        subparser.add_argument("--from-dir", type=pathlib.Path)
        subparser.add_argument("--keep", type=int, default=2)
    arguments = parser.parse_args(argv)
    try:
        if arguments.validate_config is not None:
            if arguments.kind:
                raise ValueError("--validate-config cannot be combined with a release command")
            validate_config(pathlib.Path(arguments.validate_config) if arguments.validate_config else None)
        elif arguments.kind:
            install_release(
                arguments.kind, arguments.tag, arguments.dest, arguments.repo, arguments.from_dir, arguments.keep
            )
        else:
            parser.error("select --validate-config, resources, or web")
    except (ValueError, OSError, EOFError, RuntimeError, sqlite3.Error, zipfile.BadZipFile, httpx.HTTPError) as error:
        print(f"Release fetcher: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

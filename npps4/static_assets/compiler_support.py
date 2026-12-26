"""Shared deterministic file, database and archive helpers for local compilers."""

import contextlib
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import zipfile

from typing import Any


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def write_json(path: pathlib.Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json_bytes(value))


def digest_file(path: pathlib.Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def relative_path(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or any(ord(char) < 32 or ord(char) == 127 or char in "\\:" for char in value)
    ):
        raise ValueError("Invalid relative asset path")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError("Invalid relative asset path")
    return value


def source_file(root: pathlib.Path, relative: str) -> pathlib.Path:
    relative_path(relative)
    path = root
    for part in relative.split("/"):
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Symlink in source module: {path}")
    if not path.is_file():
        raise ValueError(f"Missing source file: {path}")
    return path


def clone_database(source: pathlib.Path, destination: pathlib.Path) -> None:
    if source.is_symlink() or not source.is_file() or destination.exists() or destination.is_symlink():
        raise ValueError("Invalid SQLite clone source or destination")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
        with contextlib.closing(sqlite3.connect(destination)) as clone:
            original.backup(clone)
            if clone.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError(f"Invalid cloned SQLite database: {source}")


def link_or_copy(source: pathlib.Path, destination: pathlib.Path) -> None:
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Unsafe source file: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def link_tree(source: pathlib.Path, destination: pathlib.Path) -> None:
    if source.is_symlink() or not source.is_dir():
        raise ValueError(f"Unsafe source directory: {source}")
    destination.mkdir(parents=True, exist_ok=True)
    for root, directories, files in os.walk(source, followlinks=False):
        current = pathlib.Path(root)
        for directory in directories:
            path = current / directory
            if path.is_symlink():
                raise ValueError(f"Symlink in source tree: {path}")
            (destination / path.relative_to(source)).mkdir(exist_ok=True)
        for name in files:
            path = current / name
            link_or_copy(path, destination / path.relative_to(source))


def write_zip(destination: pathlib.Path, members: dict[str, bytes | pathlib.Path]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, source in sorted(members.items()):
            relative_path(name)
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, source.read_bytes() if isinstance(source, pathlib.Path) else source)


def blob_digest(value: Any, assets: dict[str, Any], references: set[str]) -> str:
    if isinstance(value, dict):
        value = value.get("sha256", value.get("digest", value.get("blob")))
    if isinstance(value, str) and value in assets:
        return blob_digest(assets[value], {}, references)
    if not isinstance(value, str) or value not in references:
        raise ValueError("Asset source is not a declared blob reference")
    return value


def entry_document(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], set[str]]:
    payload = entry["payload"]
    if not isinstance(payload, dict):
        raise ValueError("Overlay payload must be an object")
    document = payload.get("document", payload)
    if not isinstance(document, dict):
        raise ValueError("Overlay document must be an object")
    assets = {}
    for source in (payload, document):
        for key in ("assets", "blobs", "asset_blobs"):
            value = source.get(key)
            if isinstance(value, dict):
                assets.update(value)
    return document, assets, set(entry["blob_refs"])


def verified_blob(digest: str, read_blob: Any) -> bytes:
    content = read_blob(digest)
    if not isinstance(content, bytes) or not content or hashlib.sha256(content).hexdigest() != digest:
        raise ValueError(f"Missing or corrupt source blob: {digest}")
    return content


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def parse_entry_id(entry_key: str) -> int:
    if not isinstance(entry_key, str) or not entry_key.isascii() or not entry_key.isdigit():
        raise ValueError(f"Invalid numeric overlay key: {entry_key!r}")
    identity = int(entry_key)
    if identity <= 0 or str(identity) != entry_key:
        raise ValueError(f"Non-canonical numeric overlay key: {entry_key!r}")
    return identity


def quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def table_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f"PRAGMA table_info({quote(table)})")]

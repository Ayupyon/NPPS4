"""Compile canonical event artwork into localized encrypted client assets."""

import hashlib
import io
import pathlib
import struct
import zipfile
import zlib

import honkypy
import PIL.Image

from . import compiler_support, png_validation

from typing import Any


def _encrypted_member(path: str, data: bytes) -> bytes:
    context = honkypy.encrypt_setup_by_gametype("JP", pathlib.PurePosixPath(path).name, 2)
    return context.emit_header() + context.decrypt_block(data)


def _resource_name(prefix: bytes, resource: str) -> bytes:
    raw = prefix + resource.encode() + b"\0"
    return struct.pack(">H", len(raw)) + raw


def texture(path: str, image: PIL.Image.Image) -> dict[str, bytes]:
    width, height = image.size
    size = 1 << (max(width, height) - 1).bit_length()
    canvas = image.crop((0, 0, size, size))
    name = pathlib.PurePosixPath(path)
    target = path.replace("/" + name.name, "/tx_" + name.stem + ".texb")
    sprite = _resource_name(b"I", path + ".imag") + struct.pack(">HBBHHHH", 1, 4, 6, width, height, 0, 0)
    for x, y in ((0, 0), (width, 0), (width, height), (0, height)):
        sprite += struct.pack(">IIII", x << 16, y << 16, (x << 16) // size, (y << 16) // size)
    sprite += bytes((0, 1, 3, 3, 1, 2))
    body = _resource_name(b"T", target) + struct.pack(">6H", size, size, 0xCC, 4, 6, 1)
    body += b"TIMG" + struct.pack(">H", len(sprite)) + sprite + bytes(4) + zlib.compress(canvas.tobytes())
    link = target.encode() + b"\0"
    return {
        target: _encrypted_member(target, b"TEXB" + struct.pack(">I", len(body)) + body),
        path + ".imag": _encrypted_member(path + ".imag", b"LINK" + struct.pack(">I", len(link)) + link),
    }


def package(
    files: dict[str, bytes], key: str, event: dict[str, Any], kind: str, catalogs: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Populate release members and return their home binding and image descriptors."""
    compiler_support.relative_path(key)
    base = f"definitions/{key}"
    banner = files[f"{base}/assets/banner.png"]
    background = files[f"{base}/assets/background.png"]
    images = {}
    for label, content in (("banner", banner), ("background", background)):
        png_validation.validate_png(content)
        with PIL.Image.open(io.BytesIO(content)) as source:
            if source.format != "PNG" or source.size != (1380, 640):
                raise ValueError("Expected 1380x640 PNG")
            image = source.convert("RGBA")
            image.thumbnail((1024, 1024))
            images[label] = image
    revision = hashlib.sha256(compiler_support.json_bytes(event) + banner + background).hexdigest()[:32]
    directory = f"assets/image/event/published/{revision}"
    root = f"client/event-presentations/releases/{revision}"
    members: dict[str, bytes] = {}
    assets: dict[str, Any] = {}
    for label in ("banner", "background", "navi", "info", "token", "tutorial", "home_banner"):
        image = images["background" if label in ("background", "info", "tutorial") else "banner"]
        path = f"{directory}/{label}.png"
        assets[label] = {"path": path, "width": image.width, "height": image.height}
        for name, content in texture(path, image).items():
            for prefix in ("", "en/"):
                members[prefix + name] = content
    attributes = {
        name: {
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "md5": hashlib.md5(content).hexdigest(),
        }
        for name, content in members.items()
    }
    home = assets.pop("home_banner")
    tutorials = [assets.pop("tutorial")]
    manifest = compiler_support.json_bytes(
        {
            "schema_version": 1,
            "revision": revision,
            "title": event["name"][:60],
            "token_name": event["name"][:32],
            "files": attributes,
            "assets": assets,
            "tutorials": tutorials,
            "total_bytes": sum(map(len, members.values())),
        }
    )
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, content in sorted(members.items()):
            archive.writestr(zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0)), content)
    zipped = stream.getvalue()
    category = "score-match" if kind == "score_match" else "event-home"
    package_path = f"{category}/releases/{revision}/package.zip"
    binding = {
        "period_key": key,
        "art_key": key,
        "asset_path": home["path"],
        "revision": revision,
        "zip_path": package_path,
        "zip_size": len(zipped),
        "zip_sha256": hashlib.sha256(zipped).hexdigest(),
        "package_id": 900000000 + int(revision[:12], 16) % 100000000,
    }
    files.update({f"{root}/files/{name}": content for name, content in members.items()})
    files[f"{root}/manifest.json"] = manifest
    files["client/" + package_path] = zipped
    files[f"{base}/home.json"] = compiler_support.json_bytes(binding)
    catalogs["releases"][revision] = hashlib.sha256(manifest).hexdigest()
    catalogs["bindings"][key] = revision
    return binding, assets

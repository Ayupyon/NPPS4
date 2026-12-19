import asyncio
import hashlib
import pathlib

import fastapi

from . import dltype
from . import event_presentation
from . import master_overlay
from . import none as none_backend
from .. import idoltype
from ..config import config, cfgtype
from ..system import item_catalog, song_catalog, unit_catalog

from typing import Callable


def n4dlapi_factory():
    from . import n4dlapi as n4dlapi_backend

    return n4dlapi_backend


def internal_factory():
    from . import internal as internal_backend

    return internal_backend


BACKEND_FACTORY: dict[str, Callable[[], cfgtype.DownloadBackendProtocol]] = {
    "none": lambda: none_backend,
    "n4dlapi": n4dlapi_factory,
    "internal": internal_factory,
    "custom": config.get_custom_download_protocol,
}
assert config.CONFIG_DATA.download.backend is not None
_used_backend = BACKEND_FACTORY.get(config.CONFIG_DATA.download.backend)
if _used_backend is None:
    raise Exception(f"Missing or unknown backend '{config.CONFIG_DATA.download.backend}'")

CURRENT_BACKEND = _used_backend()


def get_server_version():
    global CURRENT_BACKEND
    assert CURRENT_BACKEND is not None
    return CURRENT_BACKEND.get_server_version()


def get_db_path(name: str):
    global CURRENT_BACKEND
    assert CURRENT_BACKEND is not None
    if name == "live" and (database := song_catalog.get_live_db_path()) is not None:
        return database.as_posix()
    if name == "item" and (database := item_catalog.get_item_db_path()) is not None:
        return database.as_posix()
    if name == "unit" and (database := unit_catalog.get_unit_db_path()) is not None:
        return database.as_posix()
    source = CURRENT_BACKEND.get_db_path(name)
    if name == "live" and get_server_version() == (59, 4):
        return master_overlay.prepare_live_database(
            source,
            pathlib.Path(config.ROOT_DIR) / "resources/master-overlays/live-59.4.json",
            pathlib.Path(config.get_data_directory()) / "master-overlays",
        )
    return source


async def get_update_files(
    request: fastapi.Request, platform: idoltype.PlatformType, from_client_version: tuple[int, int]
):
    global CURRENT_BACKEND
    assert CURRENT_BACKEND is not None
    if CURRENT_BACKEND is none_backend and (
        song_catalog.get_live_db_update_package() is not None
        or item_catalog.get_item_db_update_package() is not None
        or unit_catalog.get_unit_db_update_package() is not None
    ):
        return []
    return await CURRENT_BACKEND.get_update_files(request, platform, from_client_version)


async def get_batch_files(
    request: fastapi.Request, platform: idoltype.PlatformType, package_type: int, exclude: list[int]
):
    global CURRENT_BACKEND
    assert CURRENT_BACKEND is not None
    return await CURRENT_BACKEND.get_batch_files(request, platform, package_type, exclude)


def _measure_package(package: pathlib.Path) -> tuple[int, dltype.Checksum]:
    md5 = hashlib.md5(usedforsecurity=False)
    sha256 = hashlib.sha256()
    size = 0
    with package.open("rb") as source:
        while chunk := source.read(256 * 1024):
            size += len(chunk)
            md5.update(chunk)
            sha256.update(chunk)
    return size, dltype.Checksum(md5=md5.hexdigest(), sha256=sha256.hexdigest())


async def get_single_package(
    request: fastapi.Request, platform: idoltype.PlatformType, package_type: int, package_id: int
):
    global CURRENT_BACKEND
    assert CURRENT_BACKEND is not None
    if package_type == dltype.DownloadPackageType.LIVE and (
        package := song_catalog.get_custom_live_package(package_id)
    ):
        size, checksums = await asyncio.to_thread(_measure_package, package)
        return [
            dltype.BaseInfo(
                url=song_catalog.public_file_url(request, f"songs/client/live_packages/{package_id}.zip"),
                size=size,
                checksums=checksums,
            )
        ]
    return await CURRENT_BACKEND.get_single_package(request, platform, package_type, package_id)


async def get_raw_files(request: fastapi.Request, platform: idoltype.PlatformType, files: list[str]):
    global CURRENT_BACKEND
    assert CURRENT_BACKEND is not None
    event_assets_enabled = event_presentation.protocol_version() is not None
    if (
        not event_assets_enabled
        and song_catalog.get_live_db_path() is None
        and item_catalog.get_item_db_path() is None
        and unit_catalog.get_unit_db_path() is None
    ):
        return await CURRENT_BACKEND.get_raw_files(request, platform, files)

    published: dict[int, dltype.BaseInfo] = {}
    delegated: list[str] = []
    from ..system import score_match_delivery

    store = event_presentation.get_store(pathlib.Path(config.ROOT_DIR)) if event_assets_enabled else None
    for index, filename in enumerate(files):
        if override := unit_catalog.get_asset_override(filename):
            published[index] = dltype.BaseInfo(
                url=unit_catalog.public_file_url(request, f"units/{override.path}"),
                size=override.size,
                checksums=dltype.Checksum(md5=override.md5, sha256=override.sha256),
            )
            continue
        if override := item_catalog.get_asset_override(filename):
            published[index] = dltype.BaseInfo(
                url=item_catalog.public_file_url(request, f"items/{override.path}"),
                size=override.size,
                checksums=dltype.Checksum(md5=override.md5, sha256=override.sha256),
            )
            continue
        if override := song_catalog.get_asset_override(filename):
            published[index] = dltype.BaseInfo(
                url=song_catalog.public_file_url(request, f"songs/{override.path}"),
                size=override.size,
                checksums=dltype.Checksum(md5=override.md5, sha256=override.sha256),
            )
            continue
        name = filename.removeprefix("external/")
        if store is None or not name.startswith(("assets/image/event/published/", "en/assets/image/event/published/")):
            delegated.append(filename)
            continue
        try:
            sm_asset = event_presentation.ASSET.fullmatch(name)
            try:
                sm_releases = score_match_delivery.store.read_catalog()["releases"]
            except (OSError, ValueError, TypeError, KeyError):
                sm_releases = {}
            selected = score_match_delivery.store if sm_asset and sm_asset[1] in sm_releases else store
            asset = selected.raw_file(request, platform, name)
        except (OSError, ValueError, TypeError, KeyError):
            asset = None
        published[index] = asset or dltype.BaseInfo(url="", size=0, checksums=dltype.Checksum(md5="", sha256=""))

    backend = await CURRENT_BACKEND.get_raw_files(request, platform, delegated) if delegated else []
    if len(backend) != len(delegated):
        raise ValueError("Raw file response length mismatch")
    delegated_assets = iter(backend)
    return [published[index] if index in published else next(delegated_assets) for index in range(len(files))]


CURRENT_BACKEND.initialize()

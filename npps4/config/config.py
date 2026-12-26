import importlib
import json
import os
import pathlib
import runpy
import sys
import types

import Cryptodome.PublicKey.RSA

from . import cfgtype, data

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from .. import idol

ROOT_DIR = os.path.normpath(os.path.dirname(__file__) + "/../..")

os.makedirs(os.path.join(ROOT_DIR, "data"), exist_ok=True)

CONFIG_DATA = data.ConfigData.model_validate({})

try:
    with open(os.path.join(ROOT_DIR, CONFIG_DATA.main.server_private_key), "rb") as f:
        key_password = os.environ.get("NPPS_KEY_PASSWORD", CONFIG_DATA.main.server_private_key_password)
        if key_password == "":
            key_password = None

        _SERVER_KEY = Cryptodome.PublicKey.RSA.import_key(f.read(), key_password)
except IOError as e:
    raise Exception("Unable to load server private key. Double-check your configuration.") from e

try:
    import java  # type: ignore

    IS_CHAQUOPY = True
except ImportError:
    IS_CHAQUOPY = False


def get_data_directory():
    global ROOT_DIR
    return os.path.abspath(os.path.join(ROOT_DIR, CONFIG_DATA.main.data_directory)).replace("\\", "/")


def get_base_assets_directory() -> pathlib.Path | None:
    directory = CONFIG_DATA.static_assets.base_dir
    return pathlib.Path(ROOT_DIR) / directory if directory else None


def get_overlay_db_path() -> pathlib.Path:
    return pathlib.Path(ROOT_DIR) / CONFIG_DATA.static_assets.overlay_db


def get_compiled_assets_directory() -> pathlib.Path:
    return pathlib.Path(ROOT_DIR) / CONFIG_DATA.static_assets.compiled_dir


def get_active_compiled_directory() -> pathlib.Path | None:
    directory = get_compiled_assets_directory() / "current"
    return directory if directory.is_dir() else None


def get_active_module_directory(module: str) -> pathlib.Path | None:
    for root in (get_active_compiled_directory(), get_base_assets_directory()):
        if root is not None and (root / module).is_dir():
            return root / module
    return None


def get_restart_token_file() -> pathlib.Path | None:
    filename = CONFIG_DATA.static_assets.restart_token_file
    return pathlib.Path(ROOT_DIR) / filename if filename else None


def get_npps4_health_url() -> str:
    return CONFIG_DATA.static_assets.npps4_health_url


def get_max_applied_snapshots() -> int:
    return CONFIG_DATA.static_assets.max_applied_snapshots


def get_static_assets_directory() -> pathlib.Path | None:
    """Temporary root alias for loaders awaiting per-module resolution."""
    return get_active_compiled_directory() or get_base_assets_directory()


def release_pending() -> bool:
    status = get_compiled_assets_directory() / "apply-status.json"
    if not status.is_file():
        root = get_static_assets_directory()
        if root is None:
            return False
        status = root.parent / "event-status.json"
        if not status.is_file():
            return False
    return json.loads(status.read_bytes())["state"] in ("checking", "failed")


def event_stops() -> pathlib.Path:
    return pathlib.Path(os.environ.get("EVENT_STOP_FILE", str(pathlib.Path(get_data_directory()) / "event-stops.json")))


def event_directory() -> pathlib.Path:
    return get_active_module_directory("events") or pathlib.Path(ROOT_DIR) / ".uninstalled" / "events"


def get_static_assets_public_base_url() -> str:
    return CONFIG_DATA.static_assets.public_asset_base_url


def get_preview_audio_cache_directory() -> pathlib.Path:
    return pathlib.Path(ROOT_DIR) / CONFIG_DATA.static_assets.preview_audio_cache_dir


def get_preview_audio_cache_max_bytes() -> int:
    return CONFIG_DATA.static_assets.preview_audio_cache_max_mb * 1024**2


def is_maintenance():
    global ROOT_DIR
    return os.path.isfile(os.path.join(ROOT_DIR, "maintenance.txt"))


def get_latest_version():
    # TODO
    return (59, 4)


def get_server_rsa():
    global _SERVER_KEY
    return _SERVER_KEY


_SECRET_KEY: bytes = CONFIG_DATA.main.secret_key.encode("UTF-8")


def get_secret_key():
    global _SECRET_KEY
    return _SECRET_KEY


_BASE_XORPAD: bytes = CONFIG_DATA.advanced.base_xorpad.encode("UTF-8")


def get_base_xorpad():
    global _BASE_XORPAD
    return _BASE_XORPAD


_APPLICATION_KEY: bytes = CONFIG_DATA.advanced.application_key.encode("UTF-8")


def get_application_key():
    global _APPLICATION_KEY
    return _APPLICATION_KEY


def need_xmc_verify():
    global CONFIG_DATA
    return CONFIG_DATA.advanced.verify_xmc


def get_database_url():
    global CONFIG_DATA
    return CONFIG_DATA.database.url


def get_consumer_key():
    global CONFIG_DATA
    return CONFIG_DATA.advanced.consumer_key


def inject_server_info():
    global CONFIG_DATA
    return CONFIG_DATA.download.send_patched_server_info


def load_module_from_file(file: str, modulename: str):
    if IS_CHAQUOPY:
        return importlib.import_module(modulename)
    return types.SimpleNamespace(**runpy.run_path(file))


_login_bonus_module: cfgtype.LoginBonusProtocol | None = None


def get_login_bonus_protocol():
    global _login_bonus_module

    if _login_bonus_module is None:
        if filename := CONFIG_DATA.game.login_bonus:
            _login_bonus_module = load_module_from_file(os.path.join(ROOT_DIR, filename), "external.login_bonus")
        else:
            from ..system import lbonus

            _login_bonus_module = lbonus

    return _login_bonus_module


_badwords_check_module: cfgtype.BadwordsCheckProtocol | None = None


async def contains_badwords(string: str, context: "idol.BasicSchoolIdolContext") -> bool:
    global _badwords_check_module

    if _badwords_check_module is None:
        if filename := CONFIG_DATA.game.badwords:
            _badwords_check_module = load_module_from_file(os.path.join(ROOT_DIR, filename), "external.badwords")
        else:
            from ..system import badwords

            _badwords_check_module = badwords

    return await _badwords_check_module.has_badwords(string, context)


_beatmap_provider_module: cfgtype.BeatmapProviderProtocol | None = None


def get_beatmap_provider_protocol():
    global _beatmap_provider_module

    if _beatmap_provider_module is None:
        if filename := CONFIG_DATA.game.beatmaps:
            _beatmap_provider_module = load_module_from_file(os.path.join(ROOT_DIR, filename), "external.beatmap")
        else:
            from ..system import beatmap

            _beatmap_provider_module = beatmap

    return _beatmap_provider_module


_live_unit_drop_module: cfgtype.LiveUnitDropProtocol | None = None


def get_live_unit_drop_protocol():
    global _live_unit_drop_module

    if _live_unit_drop_module is None:
        if filename := CONFIG_DATA.game.live_unit_drop:
            _live_unit_drop_module = load_module_from_file(os.path.join(ROOT_DIR, filename), "external.live_unit_drop")
        else:
            from ..system import live_unit_drop

            _live_unit_drop_module = live_unit_drop

    return _live_unit_drop_module


CUSTOM_DOWNLOAD_FILE = os.path.join(ROOT_DIR, CONFIG_DATA.download.custom.file)
_custom_download_backend_module = None


def get_custom_download_protocol():
    global _custom_download_backend_module

    if _custom_download_backend_module is None:
        _custom_download_backend_module = cast(
            cfgtype.DownloadBackendProtocol,
            load_module_from_file(CUSTOM_DOWNLOAD_FILE, "external.custom_downloader"),
        )

    return _custom_download_backend_module


# HACK: Override script mode
override_script_mode = None


def _override_script_mode(mode: bool):
    global override_script_mode
    override_script_mode = mode


def is_script_mode():
    global override_script_mode
    if override_script_mode is not None:
        return override_script_mode

    # Doing "python -m npps4.script" implicitly loads "npps4" module which loads "npps4.config.config".
    # As per Python documentation, the sys.argv[0] will equal to "-m" if the module is being loaded, however
    # endpoint registration happends during loading.
    return (
        hasattr(sys, "ps1")
        or "npps4.script_dummy" in sys.modules
        or (len(sys.argv) > 0 and (sys.argv[0] == "-m" or "alembic" in sys.argv[0].lower()))
    )


def get_server_data_path():
    return os.path.join(ROOT_DIR, CONFIG_DATA.main.server_data)


_live_box_drop_module: cfgtype.LiveDropBoxProtocol | None = None


def get_live_box_drop_protocol():
    global _live_box_drop_module

    if _live_box_drop_module is None:
        if filename := CONFIG_DATA.game.live_box_drop:
            _live_box_drop_module = load_module_from_file(os.path.join(ROOT_DIR, filename), "external.live_box_drop")
        else:
            from ..system import effort

            _live_box_drop_module = effort

    return _live_box_drop_module


def get_session_expiry_time():
    global CONFIG_DATA
    return CONFIG_DATA.main.session_expiry


def is_account_export_enabled():
    global CONFIG_DATA
    return CONFIG_DATA.iex.enable_export


def store_backup_of_notes_list():
    global CONFIG_DATA
    return CONFIG_DATA.main.save_notes_list

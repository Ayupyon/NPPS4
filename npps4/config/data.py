# When editing this, please synchronize the changes with config.sample.toml (and your own config.toml).
import os
import re

import pydantic
import pydantic_settings

from typing import Annotated

_VERSION_TEST = re.compile(r"^\d+\.\d+$")


def _test_version_string(v: str):
    if re.match(_VERSION_TEST, v) is None:
        raise ValueError('"client_version" must be in form of "major.minor".')
    return v


def _test_length(l: int):
    def inner(v: str):
        nonlocal l
        if len(v) != l:
            raise ValueError(f"the length must be {l}")
        return v

    return inner


class _Main(pydantic.BaseModel):
    data_directory: Annotated[
        str, pydantic.Field(validation_alias=pydantic.AliasChoices("data_directory", "datadir"))
    ] = "data"
    secret_key: Annotated[str, pydantic.Field(validation_alias=pydantic.AliasChoices("secret_key", "secretkey"))] = (
        "Hello World"
    )
    server_private_key: Annotated[
        str, pydantic.Field(validation_alias=pydantic.AliasChoices("server_private_key", "pkey"))
    ] = "default_server_key.pem"
    server_private_key_password: Annotated[
        str, pydantic.Field(validation_alias=pydantic.AliasChoices("server_private_key_password", "pkeypass"))
    ] = ""
    server_data: Annotated[str, pydantic.Field(validation_alias=pydantic.AliasChoices("server_data", "serverdata"))] = (
        "resources/server_data.json"
    )
    session_expiry: Annotated[
        int, pydantic.Field(validation_alias=pydantic.AliasChoices("session_expiry", "tokenexpiry"))
    ] = 259200
    save_notes_list: Annotated[
        int, pydantic.Field(validation_alias=pydantic.AliasChoices("save_notes_list", "savenoteslist"))
    ] = False


class _Database(pydantic.BaseModel):
    url: str = "sqlite+aiosqlite:///data/main.sqlite3"


class _DownloadNone(pydantic.BaseModel):
    client_version: Annotated[
        str,
        pydantic.Field(validation_alias=pydantic.AliasChoices("client_version", "version")),
        pydantic.AfterValidator(_test_version_string),
    ] = "59.4"


class _DownloadNPPS4DLAPI(pydantic.BaseModel):
    server: str = ""
    shared_key: Annotated[str, pydantic.Field(validation_alias=pydantic.AliasChoices("shared_key", "key"))] = ""


class _DownloadInternal(pydantic.BaseModel):
    archive_root: Annotated[str, pydantic.Field(validation_alias=pydantic.AliasChoices("archive_root", "root"))] = ""


class _DownloadCustom(pydantic.BaseModel):
    file: str = ""


class _Download(pydantic.BaseModel):
    backend: str = ""
    send_patched_server_info: Annotated[
        bool, pydantic.Field(validation_alias=pydantic.AliasChoices("send_patched_server_info", "fixserverinfo"))
    ] = True
    none: _DownloadNone = pydantic.Field(default_factory=_DownloadNone)
    n4dlapi: _DownloadNPPS4DLAPI = pydantic.Field(default_factory=_DownloadNPPS4DLAPI)
    internal: _DownloadInternal = pydantic.Field(default_factory=_DownloadInternal)
    custom: _DownloadCustom = pydantic.Field(default_factory=_DownloadCustom)


class StaticAssets(pydantic.BaseModel):
    base_dir: str = ""
    overlay_db: str = "data/overlays.sqlite"
    compiled_dir: str = "data/compiled"
    restart_token_file: str = ""
    npps4_health_url: str = ""
    max_applied_snapshots: pydantic.PositiveInt = 10
    public_asset_base_url: str = ""
    preview_audio_cache_dir: str = "data/preview-audio-cache"
    preview_audio_cache_max_mb: pydantic.NonNegativeInt = 64

    @pydantic.model_validator(mode="before")
    @classmethod
    def reject_deprecated_keys(cls, value: object) -> object:
        if isinstance(value, dict):
            for key in value:
                if isinstance(key, str) and key.lower() in ("dir", "github"):
                    raise ValueError(_deprecated_static_assets_message(key.lower()))
        return value


def _deprecated_static_assets_message(key: str) -> str:
    return f"static_assets.{key} is deprecated; configure base_dir, overlay_db, and compiled_dir instead"


class _StaticAssetsEnvSource(pydantic_settings.EnvSettingsSource):
    def __call__(self) -> dict[str, object]:
        values = super().__call__()
        static_values = values.get("static_assets")
        if not isinstance(static_values, dict):
            static_values = {}
        environment = {key.upper(): value for key, value in os.environ.items()}
        for field in StaticAssets.model_fields:
            key = f"NPPS4_CONFIG_STATIC_ASSETS_{field.upper()}"
            if key in environment:
                static_values[field] = environment[key]
        if static_values:
            values["static_assets"] = static_values
        return values


def _reject_deprecated_sources(source: dict[str, object]) -> None:
    static_values = source.get("static_assets")
    if isinstance(static_values, dict):
        StaticAssets.reject_deprecated_keys(static_values)


def _reject_deprecated_environment() -> None:
    prefix = "NPPS4_CONFIG_STATIC_ASSETS_"
    for name in os.environ:
        key = name.upper()
        if key == prefix + "DIR":
            raise ValueError(_deprecated_static_assets_message("dir"))
        if key == prefix + "GITHUB" or key.startswith(prefix + "GITHUB_"):
            raise ValueError(_deprecated_static_assets_message("github"))


class _Game(pydantic.BaseModel):
    badwords: str = ""
    login_bonus: Annotated[str, pydantic.Field(validation_alias=pydantic.AliasChoices("login_bonus", "loginbonus"))] = (
        ""
    )
    beatmaps: str = ""
    live_unit_drop: Annotated[
        str, pydantic.Field(validation_alias=pydantic.AliasChoices("live_unit_drop", "unitdrop"))
    ] = ""
    live_box_drop: Annotated[
        str, pydantic.Field(validation_alias=pydantic.AliasChoices("live_box_drop", "boxdrop"))
    ] = ""


class _Advanced(pydantic.BaseModel):
    base_xorpad: Annotated[
        str,
        pydantic.Field(validation_alias=pydantic.AliasChoices("base_xorpad", "basekey")),
        pydantic.AfterValidator(_test_length(32)),
    ] = "eit4Ahph4aiX4ohmephuobei6SooX9xo"
    application_key: Annotated[
        str,
        pydantic.Field(validation_alias=pydantic.AliasChoices("application_key", "appkey")),
        pydantic.AfterValidator(_test_length(32)),
    ] = "b6e6c940a93af2357ea3e0ace0b98afc"
    consumer_key: Annotated[
        str, pydantic.Field(validation_alias=pydantic.AliasChoices("consumer_key", "consumerkey"))
    ] = "lovelive_test"
    verify_xmc: Annotated[bool, pydantic.Field(validation_alias=pydantic.AliasChoices("verify_xmc", "xmc"))] = True


class _ImportExport(pydantic.BaseModel):
    enable_export: Annotated[
        bool, pydantic.Field(validation_alias=pydantic.AliasChoices("enable_export", "export"))
    ] = False
    enable_import: Annotated[
        bool, pydantic.Field(validation_alias=pydantic.AliasChoices("enable_import", "import"))
    ] = False
    bypass_signature: Annotated[
        bool, pydantic.Field(validation_alias=pydantic.AliasChoices("bypass_signature", "bypass"))
    ] = False


class _Gameplay(pydantic.BaseModel):
    game_day_offset_minutes: int = pydantic.Field(default=540, ge=-1439, le=1439)
    random_live_rotation_anchor: int | None = pydantic.Field(default=None, ge=0)
    master_challenge_daily_limit: pydantic.PositiveInt | None = None
    daily_friend_scout: bool = False
    scout_audit: bool = False
    friend_mail: bool = False
    event_client_resources: bool = False
    reward_egg_policy: str | None = None
    daily_clear_required_groups: dict[int, int] = pydantic.Field(default_factory=dict)
    daily_clear_bonus_loveca: dict[int, pydantic.NonNegativeInt] = pydantic.Field(default_factory=dict)
    block_fragment_achievement_claims: bool = False
    starter_unit_numbers: list[pydantic.PositiveInt] = pydantic.Field(default_factory=list)
    starter_post_tutorial_gold: pydantic.NonNegativeInt | None = None
    energy_multiplier: Annotated[
        float, pydantic.Field(validation_alias=pydantic.AliasChoices("energy_multiplier", "lpmul"))
    ] = 1
    love_multiplier: Annotated[
        float, pydantic.Field(validation_alias=pydantic.AliasChoices("love_multiplier", "lovemul"))
    ] = 1
    secretbox_cost_multiplier: Annotated[
        float, pydantic.Field(validation_alias=pydantic.AliasChoices("secretbox_cost_multiplier", "gachacostmul"))
    ] = 1


class _AdminAPI(pydantic.BaseModel):
    host: str = "127.0.0.1"
    port: int = pydantic.Field(default=51377, ge=1, le=65535)
    admin_password_hash: str = ""
    session_secret: str = ""
    session_ttl_seconds: pydantic.PositiveInt = 43200
    cors_origins: list[str] = pydantic.Field(default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"])
    dau_tz_offset_minutes: int = pydantic.Field(default=480, ge=-720, le=840)
    cookie_secure: bool = False
    auto_start_collector: bool = True


class ConfigData(pydantic_settings.BaseSettings):
    model_config = pydantic_settings.SettingsConfigDict(
        env_prefix="NPPS4_CONFIG_",
        env_nested_delimiter="_",
        toml_file=os.environ.get("NPPS4_CONFIG", "config.toml"),
        nested_model_default_partial_update=True,
    )

    main: _Main = pydantic.Field(default_factory=_Main)
    database: _Database = pydantic.Field(default_factory=_Database)
    download: _Download = pydantic.Field(default_factory=_Download)
    static_assets: StaticAssets = pydantic.Field(default_factory=StaticAssets)
    game: _Game = pydantic.Field(default_factory=_Game)
    gameplay: _Gameplay = pydantic.Field(default_factory=_Gameplay)
    admin_api: _AdminAPI = pydantic.Field(default_factory=_AdminAPI)
    advanced: _Advanced = pydantic.Field(default_factory=_Advanced)
    iex: _ImportExport = pydantic.Field(default_factory=_ImportExport)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[pydantic_settings.BaseSettings],
        init_settings: pydantic_settings.PydanticBaseSettingsSource,
        env_settings: pydantic_settings.PydanticBaseSettingsSource,
        dotenv_settings: pydantic_settings.PydanticBaseSettingsSource,
        file_secret_settings: pydantic_settings.PydanticBaseSettingsSource,
    ) -> tuple[pydantic_settings.PydanticBaseSettingsSource, ...]:
        _reject_deprecated_environment()
        if settings_cls is ConfigData:
            toml_settings = pydantic_settings.TomlConfigSettingsSource(
                settings_cls, toml_file=os.environ.get("NPPS4_CONFIG", "config.toml")
            )
        else:
            toml_settings = pydantic_settings.TomlConfigSettingsSource(settings_cls)
        environment_settings = _StaticAssetsEnvSource(settings_cls)
        _reject_deprecated_sources(init_settings())
        _reject_deprecated_sources(environment_settings())
        _reject_deprecated_sources(dotenv_settings())
        _reject_deprecated_sources(toml_settings())
        return init_settings, environment_settings, dotenv_settings, toml_settings

    @pydantic.model_validator(mode="after")
    def check_download_mode_sane(self):
        dl = self.download
        match dl.backend:
            case None:
                raise ValueError("NPPS4 download backend is not specified")
            case "none":
                pass
            case "n4dlapi":
                if not dl.n4dlapi.server:
                    raise ValueError("NPPS4 DLAPI missing server")
            case "internal":
                if not dl.internal.archive_root:
                    raise ValueError("Missing archive-root directory")
            case "custom":
                if not dl.custom.file:
                    raise ValueError("Missing Python script for custom downloader")

        return self


__all__ = ["ConfigData"]

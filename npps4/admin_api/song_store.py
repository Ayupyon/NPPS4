"""Read installed song data and check references in server resources."""

import collections
import collections.abc
import contextlib
import json
import pathlib
import sqlite3

import fastapi

from . import song_validation
from ..config import config
from ..static_assets import overlay_store
from ..system import song_catalog

from typing import Any

Json = song_validation.Json
ENTRY_TABLES = {"normal": "normal_live_m", "special": "special_live_m", "free": "free_live_m"}
RESOURCES = pathlib.Path(config.ROOT_DIR) / "resources"
REWARD_KEYS = {"live_goal_reward_id", "live_difficulty_id"}
ID_FIELDS = ("live_track_id", "live_setting_id", "live_difficulty_id", "live_goal_reward_id")


@contextlib.contextmanager
def read_database(path: pathlib.Path | None) -> collections.abc.Iterator[sqlite3.Connection]:
    """Open a read-only snapshot without creating a missing SQLite file."""
    if path is None:
        raise fastapi.HTTPException(503, "A local SQLite database is required")
    try:
        with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
            database.row_factory = sqlite3.Row
            database.execute("BEGIN")
            yield database
    except sqlite3.Error as error:
        raise fastapi.HTTPException(503, "Could not read the local SQLite database") from error


def live_path() -> pathlib.Path:
    """Locate the active catalog, falling back to the installed client master."""
    base = config.get_base_assets_directory()
    if base is not None and (base / "songs/live.db_").is_file():
        return base / "songs/live.db_"
    if path := song_catalog.get_live_db_path():
        return path
    version = ".".join(map(str, config.get_latest_version()))
    return pathlib.Path(config.get_data_directory()) / "db" / version / "live.db_"


def rows(database: sqlite3.Connection, query: str, params: tuple = ()) -> list[Json]:
    return [dict(row) for row in database.execute(query, params)]


def read_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_bytes())


def base_metadata() -> song_catalog.CatalogMetadata:
    root = config.get_base_assets_directory()
    path = root / "songs/catalog_meta.json" if root is not None else None
    if path is None or not path.is_file():
        return song_catalog.get_metadata()
    try:
        return song_catalog.CatalogMetadata.model_validate_json(path.read_bytes())
    except (OSError, ValueError) as error:
        raise fastapi.HTTPException(503, "Could not read base song metadata") from error


def templates() -> dict[str, Json]:
    """Merge staged reward templates over the server's built-in defaults."""
    result = read_json(RESOURCES / "song_reward_templates.json")
    for entry in overlay_store.OverlayStore().list_entries("songs", "reward_template"):
        payload = entry["payload"]
        result[entry["entry_key"]] = payload.get("document", payload)
    return result


def template_summaries(source: dict[str, Json]) -> list[Json]:
    return [{"name": name, "reward_count": 1, "rewards": [reward]} for name, reward in sorted(source.items())]


def rotations() -> list[Json]:
    entry = overlay_store.OverlayStore().get_entry("songs", "rotation", "schedule")
    if entry is not None:
        return entry["payload"]["rotations"]
    with read_database(live_path()) as database:
        return rows(database, "SELECT * FROM special_live_rotation_m ORDER BY rotation_group_id, base_date")


def special_entries() -> list[Json]:
    """List selectable special entries from the installed catalog; empty when no local database exists."""
    path = live_path()
    if not path.is_file():
        return []
    disabled = base_metadata().disabled_difficulty_ids
    with read_database(path) as database:
        found = rows(
            database,
            "SELECT entry.live_difficulty_id, setting.live_track_id, track.name, track.name_en, "
            "setting.difficulty, setting.stage_level, setting.ac_flag "
            "FROM special_live_m AS entry "
            "JOIN live_setting_m AS setting USING (live_setting_id) "
            "LEFT JOIN live_track_m AS track ON track.live_track_id = setting.live_track_id WHERE setting.difficulty != 5 "
            "ORDER BY setting.live_track_id, setting.difficulty, entry.live_difficulty_id",
        )
    for entry in found:
        entry["disabled"] = entry["live_difficulty_id"] in disabled
    for overlay in overlay_store.OverlayStore().list_entries("songs", "track"):
        track = overlay["payload"].get("document", overlay["payload"])
        found = [entry for entry in found if entry["live_track_id"] != track["live_track_id"]]
        for setting in track["settings"]:
            if setting["difficulty"] == 5:
                continue
            for entry in setting["entries"]:
                if entry["mode"] == "special":
                    found.append(
                        {key: setting[key] for key in ("difficulty", "stage_level", "ac_flag")}
                        | {
                            "live_difficulty_id": entry["live_difficulty_id"],
                            "live_track_id": track["live_track_id"],
                            "name": track["name"],
                            "name_en": track.get("name_en"),
                            "disabled": track["archived"] or not track["enabled"] or not entry["enabled"],
                        }
                    )
    return found


def _track_flags(track_id: int, metadata: song_catalog.CatalogMetadata) -> Json:
    archived = track_id in metadata.archived_track_ids
    return {
        "origin": metadata.track_origins.get(str(track_id), "custom" if track_id >= 10001 else "official"),
        "enabled": track_id not in metadata.disabled_track_ids and not archived,
        "archived": archived,
    }


def _settings(
    database: sqlite3.Connection, track_id: int | None = None, *, include_technical: bool = False
) -> dict[int, list[Json]]:
    condition = " WHERE live_track_id = ?" if track_id is not None else ""
    parameters = (track_id,) if track_id is not None else ()
    grouped = collections.defaultdict(list)
    for setting in rows(database, "SELECT * FROM live_setting_m" + condition + " ORDER BY live_setting_id", parameters):
        if not include_technical and setting["difficulty"] == 5:
            continue
        setting["entries"] = []
        grouped[setting["live_track_id"]].append(setting)
    return grouped


def _populate_entries(
    database: sqlite3.Connection, settings: collections.abc.Iterable[Json], metadata: song_catalog.CatalogMetadata
) -> None:
    by_id = {setting["live_setting_id"]: setting for setting in settings}
    for setting_id, setting in by_id.items():
        if variant := metadata.random_charts.get(str(setting_id)):
            setting["random_chart"] = variant.model_dump(mode="json")
    if not by_id:
        return
    for mode, table in ENTRY_TABLES.items():
        for entry in rows(database, f"SELECT * FROM {table} ORDER BY live_difficulty_id"):
            if setting := by_id.get(entry["live_setting_id"]):
                entry["mode"] = mode
                entry["enabled"] = entry["live_difficulty_id"] not in metadata.disabled_difficulty_ids
                setting["entries"].append(entry)


def _asset_names(track: Json, settings: list[Json]) -> list[str]:
    names = [track["sound_asset"], track["title_asset"], track.get("title_asset_en")]
    names.extend(setting.get(key) for setting in settings for key in ("live_icon_asset", "live_icon_asset_en"))
    return [name.removeprefix("external/") for name in names if name]


def _asset_manifest() -> dict[str, song_catalog.AssetOverride]:
    root = config.get_base_assets_directory()
    path = root / "songs/assets_manifest.json" if root is not None else None
    if path is None or not path.is_file():
        return song_catalog.get_asset_manifest().assets
    try:
        return song_catalog.AssetManifest.model_validate_json(path.read_bytes()).assets
    except (OSError, ValueError) as error:
        raise fastapi.HTTPException(503, "Could not read base song assets") from error


def _track_rows(database: sqlite3.Connection, track_id: int | None = None) -> list[Json]:
    sql = (
        "SELECT track.*, time.live_time FROM live_track_m AS track "
        "LEFT JOIN live_time_m AS time USING (live_track_id)"
    )
    params = ()
    if track_id is not None:
        sql += " WHERE track.live_track_id = ?"
        params = (track_id,)
    return rows(database, sql + " ORDER BY track.live_track_id", params)


def event_tracks() -> list[Json]:
    """Read enabled event charts in one pass, retaining daily rotation membership."""
    metadata = base_metadata()
    with read_database(live_path()) as db:
        tracks = _track_rows(db)
        settings = _settings(db)
        _populate_entries(db, (s for group in settings.values() for s in group), metadata)
    daily = {row["live_difficulty_id"] for row in rotations()}
    result = []
    for track in tracks:
        identity = track["live_track_id"]
        if not _track_flags(identity, metadata)["enabled"]:
            continue
        charts = []
        in_rotation = False
        for setting in settings.get(identity, []):
            ids = {e["live_difficulty_id"] for e in setting["entries"] if e["enabled"]}
            if ids:
                in_rotation |= bool(ids & daily)
                charts.append(
                    {
                        key: setting[key]
                        for key in (
                            "live_setting_id",
                            "difficulty",
                            "stage_level",
                            "attribute_icon_id",
                            "s_rank_combo",
                            "swing_flag",
                            "ac_flag",
                            "live_icon_asset",
                        )
                    }
                )
                charts[-1]["live_difficulty_id"] = min(ids)
        if charts:
            result.append(
                {key: track[key] for key in ("live_track_id", "name", "name_en", "member_category", "live_time")}
                | {"charts": charts, "daily": in_rotation}
            )
    by_id = {track["live_track_id"]: track for track in result}
    daily = {row["live_difficulty_id"] for row in rotations()}
    for entry in overlay_store.OverlayStore().list_entries("songs", "track"):
        track = entry["payload"].get("document", entry["payload"])
        identity = track["live_track_id"]
        by_id.pop(identity, None)
        if track["archived"] or not track["enabled"]:
            continue
        charts = []
        in_rotation = False
        for setting in track["settings"]:
            if setting["difficulty"] == 5:
                continue
            identities = {row["live_difficulty_id"] for row in setting["entries"] if row["enabled"]}
            if identities:
                in_rotation |= bool(identities & daily)
                charts.append(
                    {
                        key: setting[key]
                        for key in (
                            "live_setting_id",
                            "difficulty",
                            "stage_level",
                            "attribute_icon_id",
                            "s_rank_combo",
                            "swing_flag",
                            "ac_flag",
                            "live_icon_asset",
                        )
                    }
                    | {"live_difficulty_id": min(identities)}
                )
        if charts:
            by_id[identity] = {
                key: track[key] for key in ("live_track_id", "name", "name_en", "member_category", "live_time")
            } | {"charts": charts, "daily": in_rotation}
    return [track for _, track in sorted(by_id.items())]


def list_tracks() -> list[Json]:
    """Read only local SQLite and catalog sidecars for the list view."""
    metadata = base_metadata()
    assets = _asset_manifest()
    compiled = song_catalog.get_live_db_path()
    with read_database(live_path()) as database:
        tracks = _track_rows(database)
        settings = _settings(database)
        _populate_entries(database, (setting for group in settings.values() for setting in group), metadata)
        rotations_ids = {
            row[0] for row in database.execute("SELECT DISTINCT live_difficulty_id FROM special_live_rotation_m")
        }

    items = []
    for track in tracks:
        track_id = track["live_track_id"]
        group = settings.get(track_id, [])
        entries = [entry for setting in group for entry in setting["entries"]]
        modes = {entry["mode"] for entry in entries}
        custom_package = (
            compiled is not None and (compiled.parent / "client/live_packages" / f"{track_id}.zip").is_file()
        )
        items.append(
            {
                key: track[key]
                for key in (
                    "live_track_id",
                    "name",
                    "name_en",
                    "name_kana",
                    "name_kana_en",
                    "member_category",
                    "live_time",
                )
            }
            | _track_flags(track_id, metadata)
            | {
                "cover_asset": group[0]["live_icon_asset"] if group else None,
                "attributes": sorted({setting["attribute_icon_id"] for setting in group}),
                "difficulties": [
                    {
                        key: setting[key]
                        for key in ("difficulty", "stage_level", "attribute_icon_id", "random_chart")
                        if key in setting
                    }
                    | {"modes": sorted({entry["mode"] for entry in setting["entries"]})}
                    for setting in group
                ],
                "has_normal": "normal" in modes,
                "has_special": "special" in modes,
                "in_rotation": any(entry["live_difficulty_id"] in rotations_ids for entry in entries),
                "has_custom_assets": custom_package or any(name in assets for name in _asset_names(track, group)),
            }
        )
    by_id = {item["live_track_id"]: item for item in items}
    rotations_ids = {row["live_difficulty_id"] for row in rotations()}
    for entry in overlay_store.OverlayStore().list_entries("songs", "track"):
        track = entry["payload"].get("document", entry["payload"])
        group = [setting for setting in track["settings"] if setting["difficulty"] != 5]
        difficulties = [entry for setting in group for entry in setting["entries"]]
        modes = {entry["mode"] for entry in difficulties}
        by_id[track["live_track_id"]] = {
            key: track.get(key)
            for key in (
                "live_track_id",
                "name",
                "name_en",
                "name_kana",
                "name_kana_en",
                "member_category",
                "live_time",
                "origin",
                "enabled",
                "archived",
            )
        } | {
            "cover_asset": group[0]["live_icon_asset"] if group else None,
            "attributes": sorted({setting["attribute_icon_id"] for setting in group}),
            "difficulties": [
                {
                    key: setting[key]
                    for key in ("difficulty", "stage_level", "attribute_icon_id", "random_chart")
                    if key in setting
                }
                | {"modes": sorted({row["mode"] for row in setting["entries"]})}
                for setting in group
            ],
            "has_normal": "normal" in modes,
            "has_special": "special" in modes,
            "in_rotation": any(row["live_difficulty_id"] in rotations_ids for row in difficulties),
            "has_custom_assets": bool(track.get("asset_overrides")),
        }
    return [item for _, item in sorted(by_id.items())]


def local_track(track_id: int) -> Json:
    """Reconstruct the source-style track document from the installed catalog."""
    entry = overlay_store.OverlayStore().get_entry("songs", "track", str(track_id))
    if entry is not None:
        document = entry["payload"].get("document", entry["payload"])
        return document | {"settings": [row for row in document["settings"] if row["difficulty"] != 5]}
    metadata = base_metadata()
    available = templates()
    with read_database(live_path()) as database:
        tracks = _track_rows(database, track_id)
        if not tracks:
            raise fastapi.HTTPException(404, "Song not found")
        track = tracks[0] | _track_flags(track_id, metadata)
        settings = _settings(database, track_id).get(track_id, [])
        _populate_entries(database, settings, metadata)
        by_entry = {entry["live_difficulty_id"]: entry for setting in settings for entry in setting["entries"]}
        for entry in by_entry.values():
            entry["goal_rewards"] = []
        if by_entry:
            placeholders = ",".join("?" for _ in by_entry)
            rewards = rows(
                database,
                f"SELECT * FROM live_goal_reward_m WHERE live_difficulty_id IN ({placeholders}) ORDER BY live_goal_reward_id",
                tuple(by_entry),
            )
            for reward in rewards:
                name = f"goal-{reward['live_goal_type']}-rank-{reward['rank']}"
                template = available.get(name, {})
                by_entry[reward["live_difficulty_id"]]["goal_rewards"].append(
                    {
                        "live_goal_reward_id": reward["live_goal_reward_id"],
                        "template": name,
                        "overrides": {
                            key: value
                            for key, value in reward.items()
                            if key not in REWARD_KEYS and template.get(key) != value
                        },
                    }
                )
    assets = _asset_manifest()
    track["asset_overrides"] = {
        name: pathlib.PurePosixPath(assets[name].path).name for name in _asset_names(track, settings) if name in assets
    }
    track["settings"] = settings
    return track


def track_identities(track: Json) -> dict[str, set[int]]:
    """Collect IDs owned by one source-style track document."""
    result: dict[str, set[int]] = {name: set() for name in ID_FIELDS}
    result["live_track_id"].add(track["live_track_id"])
    for setting in track["settings"]:
        result["live_setting_id"].add(setting["live_setting_id"])
        for entry in setting["entries"]:
            difficulty_id = entry["live_difficulty_id"]
            result["live_difficulty_id"].add(difficulty_id)
            for reward in entry.get("goal_rewards", []):
                if "live_goal_reward_id" in reward:
                    result["live_goal_reward_id"].add(reward["live_goal_reward_id"])
    return result


def local_identities(exclude_track: int | None = None) -> dict[str, set[int]]:
    """Reserve installed IDs while an updated catalog is being deployed."""
    result: dict[str, set[int]] = {name: set() for name in ID_FIELDS}
    if not live_path().is_file():
        return result
    with read_database(live_path()) as database:
        condition = "" if exclude_track is None else " WHERE live_track_id != ?"
        params = () if exclude_track is None else (exclude_track,)
        result["live_track_id"].update(
            row[0] for row in database.execute("SELECT live_track_id FROM live_track_m" + condition, params)
        )
        settings = _settings(database, include_technical=True)
        if exclude_track is not None:
            settings.pop(exclude_track, None)
        group = [setting for values in settings.values() for setting in values]
        result["live_setting_id"].update(setting["live_setting_id"] for setting in group)
        _populate_entries(database, group, base_metadata())
        result["live_difficulty_id"].update(
            entry["live_difficulty_id"] for setting in group for entry in setting["entries"]
        )
        excluded = set()
        if exclude_track is not None:
            for table in ENTRY_TABLES.values():
                excluded.update(
                    row[0]
                    for row in database.execute(
                        f"SELECT live_difficulty_id FROM {table} JOIN live_setting_m USING (live_setting_id) WHERE live_track_id = ?",
                        (exclude_track,),
                    )
                )
        for reward_id, difficulty_id in database.execute(
            "SELECT live_goal_reward_id, live_difficulty_id FROM live_goal_reward_m"
        ):
            if difficulty_id not in excluded:
                result["live_goal_reward_id"].add(reward_id)
                result["live_difficulty_id"].add(difficulty_id)
    return result


def _event_files(identities: dict[str, set[int]]) -> list[str]:
    aliases = identities | {
        "track_id": identities["live_track_id"],
        "setting_id": identities["live_setting_id"],
        "normal_live_difficulty_id": identities["live_difficulty_id"],
    }

    def matches(value: Any) -> bool:
        if isinstance(value, list):
            return any(matches(item) for item in value)
        if isinstance(value, dict):
            for key, item in value.items():
                if type(item) is int and item in aliases.get(key, ()):
                    return True
                if (
                    isinstance(item, list)
                    and key.endswith("_ids")
                    and any(type(member) is int and member in aliases.get(key[:-1], ()) for member in item)
                ):
                    return True
                if matches(item):
                    return True
        return False

    directory = RESOURCES / "events"
    found = []
    try:
        for path in sorted(directory.rglob("*.json")):
            if matches(read_json(path)):
                found.append(path.relative_to(RESOURCES).as_posix())
    except (OSError, ValueError) as error:
        raise fastapi.HTTPException(503, "Could not verify event references") from error
    store = overlay_store.OverlayStore()
    entries = store.list_entries("events") + [
        entry for entry in store.get_applied_entries() if entry["domain"] == "events"
    ]

    def selected_songs(value: Any, in_songs: bool = False) -> bool:
        if isinstance(value, dict):
            return matches(value) or any(
                selected_songs(child, in_songs or key == "songs") for key, child in value.items()
            )
        if isinstance(value, list):
            return any(selected_songs(child, in_songs) for child in value)
        if not in_songs:
            return False
        if type(value) is int:
            return value in identities["live_track_id"] or value in identities["live_setting_id"]
        return isinstance(value, str) and any(value == f"t{identity}" for identity in identities["live_track_id"])

    found.extend(
        f"events/{entry['kind']}/{entry['entry_key']}" for entry in entries if selected_songs(entry["payload"])
    )
    return sorted(set(found))


def references(
    track: Json,
    rotation_rows: list[Json],
    main_path: pathlib.Path | None,
    identities: dict[str, set[int]] | None = None,
) -> Json:
    """Count stored player references and detect event and rotation ownership."""
    if identities is None:
        identities = track_identities(track)
        if live_path().is_file():
            try:
                installed = local_track(track["live_track_id"])
            except fastapi.HTTPException as error:
                if error.status_code != 404:
                    raise
            else:
                for name, values in track_identities(installed).items():
                    identities[name].update(values)

    difficulty_ids = tuple(sorted(identities["live_difficulty_id"]))
    track_ids = tuple(sorted(identities["live_track_id"]))
    in_rotation = any(row["live_difficulty_id"] in difficulty_ids for row in rotation_rows)
    with read_database(main_path) as database:

        def count(table: str, column: str, values: tuple[int, ...]) -> int:
            if not values:
                return 0
            placeholders = ",".join("?" for _ in values)
            return database.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({placeholders})", values
            ).fetchone()[0]

        clears = count("live_clear", "live_difficulty_id", difficulty_ids)
        unlocks = count("normal_live_unlock", "live_track_id", track_ids)
        replays = count("live_replay", "live_difficulty_id", difficulty_ids)
    events = _event_files(identities)
    reason = next(
        (
            message
            for blocked, message in (
                (track["origin"] != "custom", "Official track cannot be hard-deleted"),
                (clears, "Track has LiveClear references"),
                (unlocks, "Track has NormalLiveUnlock references"),
                (replays, "Track has LiveReplay references"),
                (events, "Track is referenced by events"),
                (in_rotation, "Track is referenced by B-Side rotations"),
            )
            if blocked
        ),
        None,
    )
    return {
        "live_clear_count": clears,
        "normal_unlock_count": unlocks,
        "live_replay_count": replays,
        "event_references": events,
        "can_hard_delete": reason is None,
        "hard_delete_block_reason": reason,
    }

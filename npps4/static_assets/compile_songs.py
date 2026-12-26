"""Compile staged song tracks, charts and assets over an installed live database."""

import collections.abc
import contextlib
import datetime
import hashlib
import json
import pathlib
import sqlite3

from . import compiler_support, png_validation, previews
from ..admin_api import song_validation
from ..system import random_chart

from typing import Any

_ENTRY_TABLES = {"normal": "normal_live_m", "special": "special_live_m", "free": "free_live_m"}


def _insert(connection: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    columns = [item[1] for item in connection.execute(f'PRAGMA table_info("{table}")')]
    if not columns:
        raise ValueError(f"Missing song master table: {table}")
    quoted = ",".join(f'"{column}"' for column in columns)
    connection.execute(
        f'INSERT INTO "{table}" ({quoted}) VALUES ({",".join("?" for _ in columns)})',
        tuple(row.get(column) for column in columns),
    )


def _notes(content: bytes) -> list[dict[str, Any]]:
    if not content or len(content) > 64 * 1024**2:
        raise ValueError("Beatmap must be between 1 byte and 64 MiB")
    value = json.loads(content)
    song_validation.parse_notes(value)
    return value


def _asset_format(path: str, content: bytes) -> str:
    if not content or len(content) > 64 * 1024**2:
        raise ValueError("Song asset must be between 1 byte and 64 MiB")
    extension = pathlib.PurePosixPath(path).suffix.lower()
    extension = ".jpg" if extension == ".jpeg" else extension
    valid = {
        ".png": content.startswith(b"\x89PNG\r\n\x1a\n"),
        ".jpg": content.startswith(b"\xff\xd8\xff"),
        ".ogg": content.startswith(b"OggS"),
        ".mp3": content.startswith(b"ID3") or len(content) >= 2 and content[0] == 0xFF and content[1] & 0xE0 == 0xE0,
    }
    if not valid.get(extension):
        raise ValueError(f"Invalid song asset format: {path}")
    if extension == ".png":
        png_validation.validate_png(content)
        previews.validate_image_bytes(content)
    elif extension == ".jpg":
        previews.validate_image_bytes(content)
    return extension


def _put_chart(output: pathlib.Path, name: str, content: bytes, staged: dict[str, bytes]) -> None:
    compiler_support.relative_path(name)
    if not name.endswith(".json"):
        raise ValueError("Beatmap must be a JSON file")
    _notes(content)
    if name in staged and staged[name] != content:
        raise ValueError(f"Conflicting beatmap source: {name}")
    staged[name] = content
    path = output / "beatmaps" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_bytes(content)


def _load_charts(
    entries: list[dict[str, Any]], output: pathlib.Path, read_blob: collections.abc.Callable[[str], bytes | None]
) -> None:
    staged: dict[str, bytes] = {}
    for entry in entries:
        payload = entry["payload"]
        if not isinstance(payload, dict):
            raise ValueError("Invalid song overlay payload")
        if entry["kind"] == "beatmap":
            mappings = {entry["entry_key"]: payload.get("sha256", payload.get("blob"))}
        else:
            mappings = payload.get("charts", payload.get("beatmaps", {}))
        if not isinstance(mappings, dict):
            raise ValueError("Invalid beatmap mappings")
        for name, value in sorted(mappings.items()):
            digest = compiler_support.blob_digest(value, {}, set(entry["blob_refs"]))
            _put_chart(output, name, compiler_support.verified_blob(digest, read_blob), staged)


def _remove_track(connection: sqlite3.Connection, identity: int) -> tuple[set[int], set[int]]:
    settings = {
        row[0]
        for row in connection.execute(
            "SELECT live_setting_id FROM live_setting_m WHERE live_track_id=? AND difficulty != 5", (identity,)
        )
    }
    difficulties: set[int] = set()
    for setting in settings:
        for table in _ENTRY_TABLES.values():
            difficulties.update(
                row[0]
                for row in connection.execute(
                    f'SELECT live_difficulty_id FROM "{table}" WHERE live_setting_id=?', (setting,)
                )
            )
            connection.execute(f'DELETE FROM "{table}" WHERE live_setting_id=?', (setting,))
        connection.execute("DELETE FROM live_setting_m WHERE live_setting_id=?", (setting,))
    for difficulty in difficulties:
        connection.execute("DELETE FROM live_goal_reward_m WHERE live_difficulty_id=?", (difficulty,))
    connection.execute("DELETE FROM live_time_m WHERE live_track_id=?", (identity,))
    connection.execute("DELETE FROM live_track_m WHERE live_track_id=?", (identity,))
    return settings, difficulties


def _rewards(
    connection: sqlite3.Connection,
    difficulty: int,
    rewards: list[dict[str, Any]],
    templates: dict[str, Any],
    custom: bool,
) -> None:
    for reward in rewards:
        template = templates.get(reward["template"])
        overrides = reward.get("overrides", {})
        if not isinstance(template, dict) or not isinstance(overrides, dict) or overrides.keys() - template.keys():
            raise ValueError("Unknown reward template or invalid overrides")
        row = template | overrides
        song_validation.RewardRow.model_validate(row)
        identity = reward.get("live_goal_reward_id") or difficulty * 10000 + row["live_goal_type"] * 10 + row["rank"]
        if type(identity) is not int or not (100001 if custom else 1) <= identity < 2**63:
            raise ValueError("Invalid reward identity")
        _insert(
            connection, "live_goal_reward_m", row | {"live_goal_reward_id": identity, "live_difficulty_id": difficulty}
        )


def _track_assets(
    document: dict[str, Any],
    entry: dict[str, Any],
    sources: dict[str, Any],
    read_blob: collections.abc.Callable[[str], bytes | None],
    global_assets: dict[str, bytes],
) -> dict[str, bytes]:
    result = {}
    for virtual, value in sorted(document.get("asset_overrides", {}).items()):
        compiler_support.relative_path(virtual)
        if not virtual.startswith(("assets/", "en/assets/")):
            raise ValueError("Invalid song virtual asset")
        digest = compiler_support.blob_digest(value, sources, set(entry["blob_refs"]))
        content = compiler_support.verified_blob(digest, read_blob)
        _asset_format(virtual, content)
        if virtual in global_assets and global_assets[virtual] != content:
            raise ValueError(f"Conflicting song asset override: {virtual}")
        result[virtual] = global_assets[virtual] = content
    return result


def _setting(
    connection: sqlite3.Connection,
    setting: dict[str, Any],
    track_id: int,
    custom: bool,
    disabled: bool,
    output: pathlib.Path,
    templates: dict[str, Any],
    metadata: dict[str, Any],
) -> None:
    setting_id = setting["live_setting_id"]
    if (
        type(setting_id) is not int
        or not (50001 if custom else 1) <= setting_id < 2**63
        or setting["live_track_id"] != track_id
    ):
        raise ValueError("Invalid live setting identity or ownership")
    charts = []
    names = {setting["notes_setting_asset"]}
    if setting.get("notes_setting_asset_en"):
        names.add(setting["notes_setting_asset_en"])
    missing = setting.get("missing_beatmaps", [])
    if custom and missing or len(missing) != len(set(missing)) or not set(missing) <= names:
        raise ValueError("Invalid missing beatmap declaration")
    for name in names:
        compiler_support.relative_path(name)
        path = output / "beatmaps" / name
        if not path.is_file():
            if name not in missing:
                raise ValueError(f"Missing beatmap: {name}")
            continue
        if name in missing:
            raise ValueError("A declared missing beatmap exists")
        notes = _notes(path.read_bytes())
        if custom and setting["s_rank_combo"] > len(notes):
            raise ValueError("S rank combo exceeds beatmap note count")
        charts.append(notes)
    random = setting.get("random_chart")
    if random:
        random_chart.Configuration.model_validate(random)
        if random["algorithm"] != "sm-new-random-v2":
            raise ValueError("Unsupported random chart algorithm")
        if random["enabled"] and (
            setting["difficulty"] == 5
            or setting["lane_count"] != 9
            or setting["swing_flag"]
            or missing
            or not charts
            or any(random_chart.compatibility_error(notes) for notes in charts)
        ):
            raise ValueError("Beatmap is incompatible with random charts")
        metadata.setdefault("random_charts", {})[str(setting_id)] = random
    _insert(connection, "live_setting_m", setting)
    for entry in setting["entries"]:
        difficulty = entry["live_difficulty_id"]
        if (
            type(difficulty) is not int
            or not (50001 if custom else 1) <= difficulty < 2**63
            or 90000 <= difficulty <= 99999
            or custom
            and difficulty > 89999
        ):
            raise ValueError("Invalid or reserved song difficulty ID")
        if entry["live_setting_id"] != setting_id or entry["mode"] not in _ENTRY_TABLES:
            raise ValueError("Invalid song difficulty ownership")
        if any(
            connection.execute(f'SELECT 1 FROM "{table}" WHERE live_difficulty_id=?', (difficulty,)).fetchone()
            for table in _ENTRY_TABLES.values()
        ):
            raise ValueError("Duplicate song difficulty ID")
        _insert(connection, _ENTRY_TABLES[entry["mode"]], entry)
        if disabled or not entry["enabled"]:
            metadata["disabled_difficulty_ids"].append(difficulty)
        _rewards(connection, difficulty, entry["goal_rewards"], templates, custom)


def _compile_track(
    connection: sqlite3.Connection,
    entry: dict[str, Any],
    output: pathlib.Path,
    read_blob: collections.abc.Callable[[str], bytes | None],
    templates: dict[str, Any],
    metadata: dict[str, Any],
    global_assets: dict[str, bytes],
) -> dict[str, bytes]:
    raw, sources, _ = compiler_support.entry_document(entry)
    document = {
        key: value for key, value in raw.items() if key not in ("assets", "blobs", "asset_blobs", "charts", "beatmaps")
    }
    track = song_validation.Track.model_validate(document).model_dump(by_alias=True)
    identity = compiler_support.parse_entry_id(entry["entry_key"])
    if (
        track["live_track_id"] != identity
        or track["origin"] not in ("official", "custom")
        or not (10001 if track["origin"] == "custom" else 1) <= identity < 2**63
    ):
        raise ValueError("Invalid song track identity or origin")
    exists = connection.execute("SELECT 1 FROM live_track_m WHERE live_track_id=?", (identity,)).fetchone()
    current_origin = metadata["track_origins"].get(str(identity), "official") if exists else None
    if (exists and current_origin != track["origin"]) or (not exists and track["origin"] != "custom"):
        raise ValueError("Song origin differs from installed catalog")
    old_settings, old_difficulties = _remove_track(connection, identity)
    metadata["disabled_difficulty_ids"] = [
        value for value in metadata["disabled_difficulty_ids"] if value not in old_difficulties
    ]
    for setting_id in old_settings:
        metadata.setdefault("random_charts", {}).pop(str(setting_id), None)
    metadata["disabled_track_ids"] = [value for value in metadata["disabled_track_ids"] if value != identity]
    metadata["archived_track_ids"] = [value for value in metadata["archived_track_ids"] if value != identity]
    disabled = not track["enabled"] or track["archived"]
    if disabled:
        metadata["disabled_track_ids"].append(identity)
    if track["archived"]:
        metadata["archived_track_ids"].append(identity)
    metadata["track_origins"][str(identity)] = track["origin"]
    _insert(connection, "live_track_m", track)
    _insert(connection, "live_time_m", {"live_track_id": identity, "live_time": track["live_time"]})
    for setting in track["settings"]:
        _setting(connection, setting, identity, track["origin"] == "custom", disabled, output, templates, metadata)
    return _track_assets(document, entry, sources, read_blob, global_assets)


def compile_songs(
    base_dir: pathlib.Path,
    output_dir: pathlib.Path,
    entries: list[dict[str, Any]],
    read_blob: collections.abc.Callable[[str], bytes | None],
    generation: str,
) -> pathlib.Path:
    source = pathlib.Path(base_dir) / "songs"
    output = pathlib.Path(output_dir)
    output.mkdir(parents=True, exist_ok=False)
    database = output / "live.db_"
    compiler_support.clone_database(compiler_support.source_file(source, "live.db_"), database)
    if (source / "beatmaps").is_dir():
        compiler_support.link_tree(source / "beatmaps", output / "beatmaps")
    else:
        (output / "beatmaps").mkdir()
    _load_charts(entries, output, read_blob)
    defaults = pathlib.Path(__file__).resolve().parents[2] / "resources/song_reward_templates.json"
    templates = json.loads(defaults.read_bytes())
    metadata = json.loads(compiler_support.source_file(source, "catalog_meta.json").read_bytes())
    for key in ("archived_track_ids", "disabled_track_ids", "disabled_difficulty_ids"):
        metadata.setdefault(key, [])
    metadata.setdefault("track_origins", {})
    for entry in entries:
        if entry["domain"] != "songs" or entry["kind"] not in ("track", "rotation", "reward_template", "beatmap"):
            raise ValueError("Invalid song overlay kind")
        if entry["kind"] == "reward_template":
            payload, _, _ = compiler_support.entry_document(entry)
            song_validation.RewardRow.model_validate(payload)
            templates[entry["entry_key"]] = payload
    global_assets: dict[str, bytes] = {}
    baseline = json.loads(compiler_support.source_file(source, "assets_manifest.json").read_bytes())["assets"]
    for virtual, record in baseline.items():
        global_assets[virtual] = compiler_support.source_file(source, record["path"]).read_bytes()
    packages = {}
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        for entry in sorted(
            (entry for entry in entries if entry["kind"] == "track"),
            key=lambda item: compiler_support.parse_entry_id(item["entry_key"]),
        ):
            assets = _compile_track(connection, entry, output, read_blob, templates, metadata, global_assets)
            if assets:
                packages[compiler_support.parse_entry_id(entry["entry_key"])] = assets
        for entry in sorted(
            (entry for entry in entries if entry["kind"] == "rotation"),
            key=lambda item: (item["entry_key"] != "schedule", item["entry_key"]),
        ):
            row, _, _ = compiler_support.entry_document(entry)
            if entry["entry_key"] == "schedule":
                if not isinstance(row, dict) or set(row) != {"rotations"} or not isinstance(row["rotations"], list):
                    raise ValueError("Rotation schedule overlay must contain a rotations list")
                validated_rotations = []
                seen_rotations: set[tuple[int, str]] = set()
                for item in row["rotations"]:
                    rotation = song_validation.Rotation.model_validate(item).model_dump()
                    rotation_key = (rotation["rotation_group_id"], rotation["base_date"])
                    if rotation_key in seen_rotations:
                        raise ValueError(f"Duplicate rotation entry: {rotation_key}")
                    seen_rotations.add(rotation_key)
                    validated_rotations.append(rotation)
                connection.execute("DELETE FROM special_live_rotation_m")
                for rotation in validated_rotations:
                    _insert(connection, "special_live_rotation_m", rotation)
                continue
            rotation = song_validation.Rotation.model_validate(row).model_dump()
            connection.execute(
                "DELETE FROM special_live_rotation_m WHERE rotation_group_id=? AND base_date=?",
                (rotation["rotation_group_id"], rotation["base_date"]),
            )
            _insert(connection, "special_live_rotation_m", rotation)
        if connection.execute(
            "SELECT 1 FROM special_live_rotation_m WHERE live_difficulty_id NOT IN (SELECT live_difficulty_id FROM special_live_m) LIMIT 1"
        ).fetchone():
            raise ValueError("Song rotation refers to a missing special difficulty")
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Compiled live database failed integrity check")
        metadata["track_count"] = connection.execute("SELECT COUNT(*) FROM live_track_m").fetchone()[0]
        metadata["setting_count"] = connection.execute("SELECT COUNT(*) FROM live_setting_m").fetchone()[0]
        metadata["difficulty_count"] = sum(
            connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in _ENTRY_TABLES.values()
        )
    manifest = {}
    for virtual, content in sorted(global_assets.items()):
        extension = _asset_format(virtual, content)
        digest = hashlib.sha256(content).hexdigest()
        target = output / "assets" / f"{digest}{extension}"
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(content)
        manifest[virtual] = {
            "path": f"assets/{digest}{extension}",
            "size": len(content),
            "md5": hashlib.md5(content).hexdigest(),
            "sha256": digest,
        }
    compiler_support.write_json(output / "assets_manifest.json", {"assets": manifest})
    compiler_support.write_json(output / "reward_templates.json", templates)
    compiler_support.link_or_copy(
        compiler_support.source_file(source, "official_audio_index.json"), output / "official_audio_index.json"
    )
    metadata.update(
        revision=generation,
        built_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        db_sha256=compiler_support.digest_file(database),
    )
    for key in ("archived_track_ids", "disabled_track_ids", "disabled_difficulty_ids"):
        metadata[key] = sorted(set(metadata[key]))
    compiler_support.write_json(output / "catalog_meta.json", metadata)
    digest = compiler_support.digest_file(database)
    compiler_support.write_zip(output / "client/update" / f"live_db_{digest[:8]}.zip", {"db/live/live.db_": database})
    for identity, paths in packages.items():
        compiler_support.write_zip(output / "client/live_packages" / f"{identity}.zip", paths)
    return output

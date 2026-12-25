"""Compile v2 definitions into the four engines' existing rule formats."""

import contextlib
import datetime
import hashlib
import json
import math
import pathlib
import sqlite3

from . import schedule
from ...config import config
from .. import marathon, song_catalog
from .. import team_duty_rules
from ..medley import config as medley_config

from typing import Any


def merge(base: dict, overrides: dict) -> dict:
    result = base.copy()
    for key, value in overrides.items():
        result[key] = (
            merge(result[key], value) if isinstance(result.get(key), dict) and isinstance(value, dict) else value
        )
    return result


def timestamp_text(seconds: int) -> str:
    return datetime.datetime.fromtimestamp(seconds, datetime.UTC).isoformat()


def lookup(database: sqlite3.Connection, table: str, field: str, value: int) -> dict:
    row = database.execute(f"SELECT * FROM {table} WHERE {field} = ?", (value,)).fetchone()
    return dict(row) if row else {}


def song_metadata(database: sqlite3.Connection, difficulty_id: int) -> tuple[dict, dict, dict]:
    tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    chart = next(
        (
            row
            for table in ("normal_live_m", "special_live_m", "free_live_m")
            if table in tables
            if (row := lookup(database, table, "live_difficulty_id", difficulty_id))
        ),
        None,
    )
    if not chart:
        raise ValueError(f"Unknown live_difficulty_id {difficulty_id}")
    setting, track = setting_metadata(database, chart["live_setting_id"])
    return chart, setting, track


def setting_metadata(database: sqlite3.Connection, setting_id: int) -> tuple[dict, dict]:
    setting = lookup(database, "live_setting_m", "live_setting_id", setting_id)
    if not setting:
        raise ValueError(f"Unknown live_setting_id {setting_id}")
    track = lookup(database, "live_track_m", "live_track_id", setting["live_track_id"])
    if not track:
        raise ValueError(f"Missing master track for setting {setting_id}")
    return setting, track


def chart_bytes(setting: dict, beatmaps_dir: pathlib.Path | None = None) -> bytes:
    if beatmaps_dir is not None:
        root = beatmaps_dir.resolve()
        path = (root / setting["notes_setting_asset"]).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Invalid master beatmap path")
        return path.read_bytes()
    installed = song_catalog.get_beatmap_path(setting["notes_setting_asset"])
    if installed:
        return installed.read_bytes()
    root = (pathlib.Path(config.ROOT_DIR) / "resources/beatmaps").resolve()
    path = (root / setting["notes_setting_asset"]).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Invalid master beatmap path")
    return path.read_bytes()


def duty_asset(
    database: sqlite3.Connection, song: team_duty_rules.Song, beatmaps_dir: pathlib.Path | None = None
) -> dict:
    _, setting, track = song_metadata(database, song.live_difficulty_id)
    notes = json.loads(chart_bytes(setting, beatmaps_dir))
    if len(notes) != song.notes:
        raise ValueError(f"Team Duty beatmap note count differs for {song.live_difficulty_id}")
    metadata = dict(setting, id=song.live_difficulty_id, name=track["name"], sound_asset=track["sound_asset"])
    for suffix, thresholds in (("score", song.score_thresholds), ("combo", song.combo_thresholds)):
        if thresholds is not None:
            metadata.update({f"{rank}_rank_{suffix}": value for rank, value in zip("cbas", thresholds, strict=True)})
    return dict(
        song=metadata,
        chart=dict(
            live_difficulty_id=song.live_difficulty_id,
            is_random=False,
            ac_flag=setting["ac_flag"],
            swing_flag=setting["swing_flag"],
            notes_list=notes,
        ),
    )


def compile_song(
    database: sqlite3.Connection, kind: schedule.EventType, song: dict, beatmaps_dir: pathlib.Path | None = None
) -> dict:
    difficulty_id = song["live_difficulty_id"]
    # MF uses event-specific difficulty IDs that may have no normal/special/free chart row.
    if kind == schedule.EventType.MEDLEY_FESTIVAL and "live_setting_id" in song:
        setting, track = setting_metadata(database, song["live_setting_id"])
        chart = {}
    else:
        chart, setting, track = song_metadata(database, difficulty_id)
    supplied = {key: value for key, value in song.items() if key != "live_difficulty_id"}
    score = [setting[f"{rank}_rank_score"] for rank in "cbas"]
    combo = [setting[f"{rank}_rank_combo"] for rank in "cbas"]
    if kind == schedule.EventType.MARATHON:
        cost = supplied.get("cost", chart.get("capital_value"))
        if cost is None:
            raise ValueError(f"Missing cost/capital_value for chart {difficulty_id}")
        return {
            "id": difficulty_id,
            "setting_id": setting["live_setting_id"],
            "cost": cost,
            "base_point": 60,
        } | supplied
    if kind == schedule.EventType.SCORE_MATCH:
        return {
            **setting,
            "name": track["name"],
            "sound_asset": track["sound_asset"],
            "id": difficulty_id,
            "phase": 0,
            "random_flag": 0,
        } | supplied
    if kind == schedule.EventType.TEAM_DUTY:
        lp = supplied.get("lp", chart.get("capital_value"))
        if lp is None:
            raise ValueError(f"Missing lp/capital_value for chart {difficulty_id}")
        if "duration" in supplied:
            duration_value = supplied["duration"]
        else:
            tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            duration = (
                lookup(database, "live_time_m", "live_track_id", track["live_track_id"])
                if "live_time_m" in tables
                else {}
            )
            if "live_time" not in duration or duration["live_time"] is None:
                raise ValueError(
                    f"Missing duration/live_time_m for track {track['live_track_id']} (chart {difficulty_id})"
                )
            duration_value = math.ceil(duration["live_time"])
        return (
            dict(
                live_difficulty_id=difficulty_id,
                live_setting_id=setting["live_setting_id"],
                difficulty=setting["difficulty"],
                lp=lp,
                notes=len(json.loads(chart_bytes(setting, beatmaps_dir))),
                duration=duration_value,
                base_points=40,
                score_target=score[-1] * 4,
                perfect_target=combo[-1] * 3,
                score_thresholds=score,
                combo_thresholds=combo,
            )
            | supplied
        )
    raw = chart_bytes(setting, beatmaps_dir)
    return (
        dict(
            live_difficulty_id=difficulty_id,
            live_setting_id=setting["live_setting_id"],
            track_id=track["live_track_id"],
            title=track["name"],
            difficulty=setting["difficulty"],
            attribute=setting["attribute_icon_id"],
            notes=len(json.loads(raw)),
            score_s=score[-1],
            score_limits=score,
            combo_limits=combo,
            chart_sha256=hashlib.sha256(raw).hexdigest(),
        )
        | supplied
    )


def _live_database(path: pathlib.Path | None) -> sqlite3.Connection:
    if path is None:
        return marathon.client_database("live")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def compile_event(
    data: dict,
    base: pathlib.Path,
    *,
    live_database: pathlib.Path | None = None,
    beatmaps_dir: pathlib.Path | None = None,
) -> schedule.Event:
    kind = schedule.EventType(data["event_type"])
    if kind == schedule.EventType.CHALLENGE_FESTIVAL:
        raise ValueError("CF requires an explicit v1 per-round definition; v2 compilation is not available")
    key = data["instance_key"]
    event_id = data["event_id"]
    timing = data["schedule"]
    window = schedule.Window(
        **{
            name: schedule.timestamp(timing[name])
            for name in ("open_at", "start_at", "end_at", "settle_until", "close_at")
        }
    )
    preset = schedule.read(base / data["rule_preset"])
    if preset["event_type"] != kind:
        raise ValueError("Rule preset event type mismatch")
    rules = merge(preset["rules"], data.get("rules_override", {}))
    content = data["content"]
    presentation = data["presentation"]
    gate = data.get("client_gate", {})
    cheer = data.get("cheer_units", [])
    description = data.get("description", "")
    category = data.get("member_category", 1)
    with contextlib.closing(_live_database(live_database)) as database:
        database.row_factory = sqlite3.Row
        songs = [compile_song(database, kind, song, beatmaps_dir) for song in content["songs"]]
    options: dict[str, Any] = {}
    match kind:
        case schedule.EventType.MARATHON:
            if data.get("static_release"):
                with contextlib.closing(_live_database(live_database)) as database:
                    database.row_factory = sqlite3.Row
                    occupied = {
                        row[0]
                        for table in ("normal_live_m", "special_live_m", "free_live_m")
                        if database.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                        ).fetchone()
                        for row in database.execute(
                            f"SELECT live_difficulty_id FROM {table} WHERE live_difficulty_id BETWEEN 90000 AND 99999"
                        )
                    }
                    for index, song in enumerate(songs):
                        goals = [
                            dict(row)
                            for row in database.execute(
                                "SELECT * FROM live_goal_reward_m WHERE live_difficulty_id=?", (song["id"],)
                            )
                        ]
                        if len(goals) != 12:
                            raise ValueError(f"Missing song goals for {song['id']}")
                        # Reserve aliases in the native extra-chart range. Ordinary charts retain LP play.
                        alias = 90000 + index
                        if alias in occupied or alias > 99999:
                            raise ValueError(f"Marathon chart alias collision: {alias}")
                        song.update(id=alias, goals=goals)
            dates = {
                field: timestamp_text(value)
                for field, value in zip(
                    ("open", "start", "end", "close"),
                    (window.open_at, window.start_at, window.end_at, window.close_at),
                    strict=True,
                )
            }
            rules |= dict(
                key=key,
                event_id=event_id,
                name=data["name"],
                description=description,
                **dates,
                settlement_grace_seconds=window.settle_until - window.end_at,
                songs=songs,
                cheer_units=cheer,
                banner_asset=presentation["banner_asset"],
                point_icon_asset=presentation["point_icon_asset"],
                point_name=presentation["point_name"],
            )
            options = {k: content[k] for k in ("normal_live_rewards", "event_live_rewards") if k in content}
            marathon.validate_policy(
                dict(schema_version=1, periods=[rules], static_release=data.get("static_release", False), **options)
            )
            options["descriptor"] = {"member_category": category}
        case schedule.EventType.SCORE_MATCH:
            rules |= dict(
                instance=key,
                event_id=event_id,
                name=data["name"],
                enabled=True,
                songs=songs,
                open=window.open_at,
                start=window.start_at,
                end=window.end_at,
                close=window.close_at,
                finish_grace_seconds=window.settle_until - window.end_at,
                cheer_units=cheer,
                art_key=presentation["art_key"],
            )
            rules["phase2"] = schedule.timestamp(content.get("phase2_at", window.start_at))
            options = {}
            for field in ("home_manifest", "presentation_catalog"):
                if field in presentation:
                    candidate = (base / presentation[field]).resolve()
                    options[field] = str(candidate) if candidate.is_file() else presentation[field]
            options["descriptor"] = dict(description=description, member_category=category)
        case schedule.EventType.TEAM_DUTY:
            rules |= dict(
                instance=key,
                event_id=event_id,
                start=window.start_at,
                end=window.end_at,
                finish_grace=window.settle_until - window.end_at,
                songs=songs,
            )
            rules = team_duty_rules.Rules.model_validate_json(json.dumps(rules))
            costs = {}
            for song in rules.songs:
                difficulty = str(song.difficulty)
                if costs.setdefault(difficulty, song.lp) != song.lp:
                    raise ValueError("Team Duty requires a common LP cost per difficulty")
            options = dict(
                content.get("options", {}),
                enabled=True,
                name=data["name"],
                description=description,
                member_category=category,
                cheer_units=cheer,
                lp_costs=costs,
                presentation=presentation,
                banner_asset=presentation["banner_asset"],
                minimum_song_asset_revision=gate.get("minimum_song_asset_revision", 0),
            )
            for field, target in (("assets", "assets_data"), ("content_manifest", "content_package")):
                if field in content:
                    options[target] = schedule.read(base / content[field])
            if "assets_data" not in options:
                with contextlib.closing(_live_database(live_database)) as database:
                    database.row_factory = sqlite3.Row
                    options["assets_data"] = {
                        str(song.live_difficulty_id): duty_asset(database, song, beatmaps_dir) for song in rules.songs
                    }
        case schedule.EventType.MEDLEY_FESTIVAL:
            resolved_rules = medley_config.Rules.model_validate(
                {"description": "", "provenance": "custom_candidate"} | rules
            )
            event = medley_config.Event.model_validate(
                dict(
                    instance_id=event_id,
                    historical_period=key,
                    name=data["name"],
                    member_category=category,
                    native_test_revision=gate.get("native_test_revision"),
                    open_at=window.open_at,
                    start_at=window.start_at,
                    end_at=window.end_at,
                    settle_until=window.settle_until,
                    close_at=window.close_at,
                    claim_until=schedule.timestamp(timing.get("claim_until", window.close_at)),
                    template_version=resolved_rules.version,
                    template_sha256=medley_config.digest(resolved_rules),
                    songs=songs,
                    rewards=content.get("rewards", []),
                    rank_rewards=content.get("rank_rewards", []),
                    yell=cheer,
                    assets=presentation,
                )
            )
            rules = medley_config.Package(event, resolved_rules)
            options["description"] = description
    if "server_info_instance" in data:
        options["server_info_instance"] = data["server_info_instance"]
    return schedule.Event(kind, event_id, key, window, rules, options, enabled=data.get("enabled", True))

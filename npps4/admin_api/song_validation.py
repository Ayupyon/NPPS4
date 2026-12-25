"""Validate editor payloads against the static songs repository format."""

import base64
import collections
import datetime
import json
import math
import pathlib

import fastapi
import pydantic

from ..static_assets import compiler_support, previews
from ..system import live_model, random_chart as chart_model

from typing import Annotated, Any, Literal

Json = dict[str, Any]
Mode = Literal["normal", "special", "free"]
Origin = Literal["official", "custom"]
SQLInt = Annotated[int, pydantic.Field(ge=-(2**63), lt=2**63)]
EditorID = Annotated[int, pydantic.Field(ge=0, lt=2**63)] | None
LP_QUOTAS = {5: 5, 10: 10, 15: 16, 25: 27}
MAX_ASSET_BYTES = 20 * 1024**2
MAX_TOTAL_ASSET_BYTES = 30 * 1024**2
ASSET_MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".mp3": "audio/mpeg", ".ogg": "audio/ogg"}


class EditorModel(pydantic.BaseModel):
    """Use the types emitted by the catalog and the editor."""

    model_config = pydantic.ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class RewardRow(EditorModel):
    live_goal_type: SQLInt
    rank: SQLInt
    add_type: SQLInt
    item_id: SQLInt
    item_category_id: SQLInt | None = None
    amount: SQLInt
    item_option: str | None = None


class Reward(EditorModel):
    live_goal_reward_id: Annotated[int, pydantic.Field(gt=0, lt=2**63)] | None = None
    template: str
    overrides: Json = pydantic.Field(default_factory=dict)


class Entry(EditorModel):
    mode: Mode
    live_difficulty_id: EditorID = None
    live_setting_id: EditorID = None
    enabled: bool = True
    capital_type: SQLInt | None = None
    capital_value: SQLInt | None = None
    default_unlocked_flag: SQLInt | None = None
    c_rank_complete: SQLInt | None = None
    b_rank_complete: SQLInt | None = None
    a_rank_complete: SQLInt | None = None
    s_rank_complete: SQLInt | None = None
    exclude_clear_count_flag: SQLInt | None = None
    exclude_effort_point_flag: SQLInt | None = None
    exclude_live_bonus_flag: SQLInt | None = None
    random_flag: SQLInt | None = None
    goal_rewards: list[Reward] = pydantic.Field(default_factory=list)


class Setting(EditorModel):
    live_setting_id: EditorID = None
    live_track_id: EditorID = None
    difficulty: Literal[1, 2, 3, 4, 6]
    random_chart: chart_model.Configuration | None = None
    stage_level: SQLInt
    attribute_icon_id: SQLInt
    live_icon_asset: str
    live_icon_asset_en: str | None = None
    asset_movie_id: SQLInt | None = None
    asset_background_id: SQLInt
    notes_setting_asset: str
    notes_setting_asset_en: str | None = None
    c_rank_score: SQLInt
    b_rank_score: SQLInt
    a_rank_score: SQLInt
    s_rank_score: SQLInt
    c_rank_combo: SQLInt
    b_rank_combo: SQLInt
    a_rank_combo: SQLInt
    s_rank_combo: Annotated[SQLInt, pydantic.Field(ge=0)]
    ac_flag: SQLInt
    swing_flag: SQLInt
    lane_count: SQLInt
    release_tag: str | None = None
    encryption_release_id: SQLInt | None = pydantic.Field(None, alias="_encryption_release_id")
    missing_beatmaps: list[str] = pydantic.Field(default_factory=list)
    entries: list[Entry]


class Track(EditorModel):
    live_track_id: EditorID = None
    origin: Origin = "custom"
    enabled: bool = True
    archived: bool = False
    name: str
    name_en: str | None = None
    name_kana: str
    name_kana_en: str | None = None
    member_category: SQLInt
    member_tag_id: SQLInt
    unit_type_id: SQLInt | None = None
    live_time: Annotated[float, pydantic.Field(ge=0)]
    title_asset: str
    title_asset_en: str | None = None
    sound_asset: str
    release_tag: str | None = None
    encryption_release_id: SQLInt | None = pydantic.Field(None, alias="_encryption_release_id")
    asset_overrides: dict[str, str] = pydantic.Field(default_factory=dict)
    settings: list[Setting]


class AssetUpload(EditorModel):
    content_base64: str
    content_type: str


class SongEdit(EditorModel):
    expected_revision: Annotated[int, pydantic.Field(ge=0)]
    commit_message: Annotated[str, pydantic.Field(min_length=1)] = "feat(songs): update song"
    track: Track
    chart_uploads: dict[str, list[Any]] = pydantic.Field(default_factory=dict)
    chart_deletes: list[str] = pydantic.Field(default_factory=list)
    asset_uploads: dict[str, AssetUpload] = pydantic.Field(default_factory=dict)
    asset_deletes: list[str] = pydantic.Field(default_factory=list)


class StatusEdit(EditorModel):
    enabled: bool
    archived: bool
    expected_revision: Annotated[int, pydantic.Field(ge=0)]


class Rotation(EditorModel):
    rotation_group_id: SQLInt
    live_difficulty_id: SQLInt
    base_date: str

    @pydantic.field_validator("base_date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                datetime.datetime.strptime(value, pattern)
                return value
            except ValueError:
                continue
        raise ValueError("Expected a rotation base date with date and time")


class RotationEdit(EditorModel):
    expected_revision: Annotated[int, pydantic.Field(ge=0)]
    rotations: list[Rotation]


class BeatmapRequest(EditorModel):
    notes: list[Any]
    capital_value: SQLInt = 0
    ac_flag: SQLInt = 0


class CheckedNote(live_model.LiveNote):
    """Apply the catalog's numeric constraints to the gameplay note schema."""

    model_config = pydantic.ConfigDict(strict=True, allow_inf_nan=False)

    timing_sec: Annotated[float, pydantic.Field(ge=0)]
    position: Annotated[int, pydantic.Field(ge=1, le=9)]
    speed: Annotated[float, pydantic.Field(gt=0)] = 1.0

    @pydantic.field_validator("vanish", mode="before")
    @classmethod
    def validate_vanish(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("vanish must be an integer in 0..2")
        return value

    @pydantic.model_validator(mode="after")
    def validate_end_time(self):
        if self.effect in (3, 13) and not math.isfinite(self.timing_sec + self.effect_value):
            raise ValueError("hold end time must be finite")
        return self


_NOTES = pydantic.TypeAdapter(list[CheckedNote])


def validation_detail(error: pydantic.ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, entry['loc']))}: {entry['msg']}" for entry in error.errors(include_input=False)
    )


def chart_name(name: str, status_code: int = 422) -> str:
    try:
        compiler_support.relative_path(name)
        if "/" in name or not name.endswith(".json"):
            raise ValueError("Chart filenames must end in .json and contain no directory components")
    except ValueError as error:
        raise fastapi.HTTPException(status_code, str(error)) from error
    return name


def safe_path(name: str) -> str:
    try:
        return compiler_support.relative_path(name)
    except ValueError as error:
        raise fastapi.HTTPException(422, str(error)) from error


def encode(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def parse_notes(notes: Any) -> list[CheckedNote]:
    return _NOTES.validate_python(notes)


def marathon_warnings(
    notes: list[CheckedNote], capital_value: int | None, ac_flag: int, capital_type: int | None = 1
) -> list[str]:
    warnings = []
    if ac_flag:
        warnings.append("Marathon excludes AC charts")
    if any(note.speed != 1 for note in notes):
        warnings.append("Marathon excludes variable-speed charts")
    quota = LP_QUOTAS.get(capital_value) if capital_value is not None and capital_type == 1 else None
    if quota is None:
        warnings.append("Marathon does not support this LP cost")
    elif not ac_flag:
        taps = sum(note.effect == 1 for note in notes)
        if taps < quota:
            warnings.append(f"Marathon needs {quota} plain taps for this LP cost. This chart has {taps}.")
    return warnings


def beatmap_stats(notes: list[CheckedNote]) -> Json:
    total = len(notes)
    holds = {3, 13}
    density: collections.Counter[int] = collections.Counter()
    duration = 0.0
    for note in notes:
        density[int(note.timing_sec) // 5 * 5] += 1
        end = note.timing_sec + max(note.effect_value, 0) if note.effect in holds else note.timing_sec
        duration = max(duration, end)
    return {
        "total_notes": total,
        "tap_notes": sum(note.effect < 10 and note.effect not in holds for note in notes),
        "hold_notes": sum(note.effect in holds for note in notes),
        "swing_notes": sum(note.effect >= 10 for note in notes),
        "star_notes": sum(note.effect in (4, 14) for note in notes),
        "duration_sec": duration,
        "has_variable_speed": any(note.speed != 1 for note in notes),
        "recommended_combos": {
            rank: (total * proportion + 5) // 10 for rank, proportion in (("c", 3), ("b", 5), ("a", 7), ("s", 10))
        },
        "density_bins": [{"second": second, "count": count} for second, count in sorted(density.items())],
    }


def asset_extension(name: str) -> str:
    extension = pathlib.PurePosixPath(name).suffix.lower()
    return ".jpg" if extension == ".jpeg" else extension


def asset_path(name: str) -> str:
    if not safe_path(name).startswith("assets/") or asset_extension(name) not in ASSET_MEDIA_TYPES:
        raise fastapi.HTTPException(422, f"Unsupported asset path {name!r}")
    return name


def decode_assets(uploads: dict[str, AssetUpload]) -> dict[str, bytes]:
    decoded = {}
    total = 0
    for name, upload in uploads.items():
        extension = asset_extension(asset_path(name))
        try:
            if len(upload.content_base64) > ((MAX_ASSET_BYTES + 2) // 3) * 4:
                raise ValueError("Asset exceeds 20 MB")
            content = base64.b64decode(upload.content_base64, validate=True)
        except ValueError as error:
            raise fastapi.HTTPException(422, f"{name}: invalid base64 or asset exceeds 20 MB") from error
        total += len(content)
        if not content or len(content) > MAX_ASSET_BYTES or total > MAX_TOTAL_ASSET_BYTES:
            raise fastapi.HTTPException(422, "Asset uploads must fit within 20 MB per file and 30 MB total")
        signatures = {
            ".png": content.startswith(b"\x89PNG\r\n\x1a\n"),
            ".jpg": content.startswith(b"\xff\xd8\xff"),
            ".ogg": content.startswith(b"OggS"),
            ".mp3": content.startswith(b"ID3")
            or (len(content) >= 2 and content[0] == 0xFF and content[1] & 0xE0 == 0xE0),
        }
        if not signatures[extension] or upload.content_type != ASSET_MEDIA_TYPES[extension]:
            raise fastapi.HTTPException(422, f"{name}: asset format, content type and magic bytes must match")
        if extension in (".png", ".jpg"):
            try:
                previews.validate_image_bytes(content)
            except ValueError as error:
                raise fastapi.HTTPException(422, f"{name}: invalid image data: {error}") from error
        decoded[name] = content
    return decoded


def entry_document(entry: Entry, setting_id: int, templates: dict[str, Json], custom: bool) -> Json:
    """Serialize the exact columns for an entry's selected mode."""
    common = {
        "capital_type",
        "capital_value",
        "c_rank_complete",
        "b_rank_complete",
        "a_rank_complete",
        "s_rank_complete",
    }
    fields = {
        "free": {"random_flag"},
        "normal": common | {"default_unlocked_flag"},
        "special": common | {"exclude_clear_count_flag", "exclude_effort_point_flag", "exclude_live_bonus_flag"},
    }[entry.mode]
    document = entry.model_dump(exclude_none=True, include=fields)
    if document.keys() != fields or entry.live_setting_id not in (None, 0, setting_id):
        raise fastapi.HTTPException(422, f"Invalid {entry.mode} entry columns or parent setting")
    rewards = []
    seen = set()
    for reward in entry.goal_rewards:
        template = templates.get(reward.template)
        if template is None or reward.overrides.keys() - template.keys():
            raise fastapi.HTTPException(422, f"Invalid reward template or overrides for {reward.template!r}")
        try:
            row = RewardRow.model_validate(template | reward.overrides)
        except pydantic.ValidationError as error:
            raise fastapi.HTTPException(422, validation_detail(error)) from error
        assert entry.live_difficulty_id is not None
        reward_id = reward.live_goal_reward_id or (
            entry.live_difficulty_id * 10_000 + row.live_goal_type * 10 + row.rank
        )
        if not (100001 if custom else 1) <= reward_id < 2**63:
            raise fastapi.HTTPException(422, f"Invalid live_goal_reward_id {reward_id}")
        if reward_id in seen:
            raise fastapi.HTTPException(409, f"Duplicate live_goal_reward_id {reward_id}")
        seen.add(reward_id)
        rewards.append(reward.model_dump(exclude_none=True) | {"live_goal_reward_id": reward_id})
    return document | {
        "mode": entry.mode,
        "enabled": entry.enabled,
        "live_difficulty_id": entry.live_difficulty_id,
        "live_setting_id": setting_id,
        "goal_rewards": rewards,
    }

"""Typed item editor payloads and source-level integrity checks."""

import json

import fastapi
import pydantic

from ..static_assets import compiler_support, png_validation

from typing import Annotated, Any, Literal

Kind = Literal["general", "recovery"]
Origin = Literal["official", "custom"]
Json = dict[str, Any]
MINIMUM_ID = 1000001
PROTECTED_IDS = (2, 3, 4)
TABLES = {"general": ("kg_item_m", "item_id", 1000), "recovery": ("recovery_item_m", "recovery_item_id", 8000)}
SUBTABLES = {
    "buff": "buff_item_m",
    "unit_reinforce": "unit_reinforce_item_m",
    "unit_reinforce_target_units": "unit_reinforce_item_target_unit_m",
    "unit_enhance": "unit_enhance_item_m",
    "change_delegate": "change_delegate_item_m",
    "user_rank_up": "user_rank_up_item_m",
    "item_exchange": "item_exchange_m",
    "lottery_ticket": "lottery_ticket_item_m",
}
ICON_FIELDS = tuple(
    name + suffix
    for name in ("icon_image_asset", "image_asset", "small_asset", "middle_asset", "large_asset")
    for suffix in ("", "_en")
)
ItemID = Annotated[int, pydantic.Field(strict=True, gt=0, lt=2**63)]


class Model(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    @pydantic.field_validator("*")
    @classmethod
    def _sqlite_integer(cls, value: Any) -> Any:
        if type(value) is int and not -(2**63) <= value < 2**63:
            raise ValueError("Integer is outside SQLite's signed 64-bit range")
        return value


class GeneralItem(Model):
    item_id: ItemID | None = None
    item_tab_id: int = 1
    name: str | None = None
    name_en: str | None = None
    item_category_id: int | None = None
    item_sub_category_id: int | None = 1
    effect_value: int | None = None
    image_asset: str | None = None
    image_asset_en: str | None = None
    icon_image_asset: str | None = None
    icon_image_asset_en: str | None = None
    description: str | None = None
    description_en: str | None = None
    rank: int | None = None
    enhancement_exp_id: int | None = None
    enhancement_pattern_id: int | None = None
    merchandise_group_id: int | None = None
    merchandise_flag: int = 0
    release_tag: str | None = None
    encryption_release_id: int | None = pydantic.Field(default=None, alias="_encryption_release_id")


class RecoveryItem(Model):
    recovery_item_id: ItemID | None = None
    name: str
    name_en: str | None = None
    recovery_type: Literal[1, 2]
    recovery_value: Annotated[int, pydantic.Field(gt=0, lt=2**63)]
    small_asset: str | None = None
    small_asset_en: str | None = None
    middle_asset: str | None = None
    middle_asset_en: str | None = None
    large_asset: str | None = None
    large_asset_en: str | None = None
    description: str
    description_en: str | None = None
    release_tag: str | None = None
    encryption_release_id: int | None = pydantic.Field(default=None, alias="_encryption_release_id")


class OwnedRow(Model):
    item_id: ItemID | None = None


class Buff(OwnedRow):
    buff_type: int
    buff_logic: int
    buff_amount: int
    limit_logic: int
    limit_amount: int
    event_id: int | None = None


class UnitReinforce(OwnedRow):
    reinforce_type: int
    addition_value: int
    event_id: int | None = None


class TargetUnit(OwnedRow):
    unit_id: int


class UnitEnhance(OwnedRow):
    unit_id: int | None = None
    rarity: int | None = None
    enhance_type: int
    enhance_amount: int


class ChangeDelegate(OwnedRow):
    unit_type_id: int
    rarity: int


class UserRankUp(OwnedRow):
    use_limit_rank: int | None = None
    use_limit_rank_min: int | None = None


class ItemExchange(OwnedRow):
    next_item_id: int
    amount: int
    game_coin_amount: int


class LotteryTicket(OwnedRow):
    lottery_ticket_id: int


class Expire(OwnedRow):
    add_type: int
    expire_date: str


class ItemDocument(Model):
    origin: Origin = "custom"
    archived: bool = False
    item: GeneralItem | RecoveryItem
    buff: Buff | None = None
    unit_reinforce: UnitReinforce | None = None
    unit_reinforce_target_units: list[TargetUnit] = pydantic.Field(default_factory=list)
    unit_enhance: UnitEnhance | None = None
    change_delegate: ChangeDelegate | None = None
    user_rank_up: UserRankUp | None = None
    item_exchange: ItemExchange | None = None
    lottery_ticket: LotteryTicket | None = None
    expire: Expire | None = None
    asset_overrides: dict[str, str] = pydantic.Field(default_factory=dict)


class ItemEdit(Model):
    document: ItemDocument
    expected_revision: int = pydantic.Field(ge=0)
    commit_message: Annotated[str, pydantic.Field(min_length=1, max_length=300)] = "feat(items): update item"
    asset_uploads: dict[str, str] = pydantic.Field(default_factory=dict)
    asset_deletes: list[str] = pydantic.Field(default_factory=list)


class ArchiveEdit(Model):
    archived: bool
    expected_revision: int = pydantic.Field(ge=0)


class RestoreEdit(Model):
    expected_revision: int = pydantic.Field(ge=0)


class UsageStats(Model):
    owner_count: int
    total_amount: int
    static_references: list[str]


class ItemSummary(Model):
    kind: Kind
    item_id: int
    origin: Origin
    archived: bool
    protected: bool
    name: str | None
    name_en: str | None
    description: str | None
    description_en: str | None
    subtype: str
    subtype_label: str
    effect_summary: str
    in_game_usable: bool
    usage_note: str
    icon_url: str | None
    has_custom_assets: bool
    overridden: bool


class Subtype(Model):
    value: str
    label: str


class ItemList(Model):
    items: list[ItemSummary]
    total: int
    page: int
    page_size: int
    subtypes: list[Subtype]
    revision: int


class ItemDetail(ItemDocument):
    kind: Kind
    item_id: int
    protected: bool
    subtype: str
    subtype_label: str
    effect_summary: str
    in_game_usable: bool
    usage_note: str
    asset_previews: dict[str, str]
    usage_stats: UsageStats
    can_restore: bool
    overridden: bool
    revision: int


class MutationResult(Model):
    kind: Kind
    item_id: int
    revision: int
    document: ItemDocument | None = None
    deleted: bool = False


def encode(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def document(value: ItemDocument, kind: Kind, identity: int, previous: Json | None) -> Json:
    """Normalize an editor document and enforce immutable identity and currency keys."""
    expected = GeneralItem if kind == "general" else RecoveryItem
    if not isinstance(value.item, expected):
        raise fastapi.HTTPException(422, f"Expected {kind} item fields")
    result = value.model_dump(by_alias=True, exclude_none=True)
    # SQLite nullable columns still belong in the master row.
    result["item"] = value.item.model_dump(by_alias=True)
    for name in (*SUBTABLES, "expire"):
        row = getattr(value, name)
        if row:
            result[name] = [entry.model_dump() for entry in row] if isinstance(row, list) else row.model_dump()
    key = TABLES[kind][1]
    if result["item"].get(key) not in (None, identity):
        raise fastapi.HTTPException(422, "Item ID cannot change")
    result["item"][key] = identity
    if previous is None:
        result["origin"] = "custom"
    elif result["origin"] != previous["origin"]:
        raise fastapi.HTTPException(422, "Item origin cannot change")
    if result["origin"] == "custom" and identity < MINIMUM_ID:
        raise fastapi.HTTPException(422, "Custom item ID must be >= 1000001")
    if (
        kind == "general"
        and identity in PROTECTED_IDS
        and (result["origin"] != "official" or result["archived"] or result["item"]["item_category_id"] != identity)
    ):
        raise fastapi.HTTPException(422, "Protected currency cannot be archived or change key fields")
    for name in SUBTABLES:
        rows = result.get(name)
        if not rows:
            result.pop(name, None)
            continue
        if kind != "general":
            raise fastapi.HTTPException(422, "Recovery items cannot own general sub-tables")
        rows = rows if isinstance(rows, list) else [rows]
        for row in rows:
            if row["item_id"] is None:
                row["item_id"] = identity
            if row["item_id"] != identity:
                raise fastapi.HTTPException(422, f"{name}: sub-table item_id mismatch")
    targets = result.get("unit_reinforce_target_units", [])
    if len({row["unit_id"] for row in targets}) != len(targets):
        raise fastapi.HTTPException(422, "Duplicate reinforcement target unit_id")
    if targets and not result.get("unit_reinforce"):
        raise fastapi.HTTPException(422, "Targets require unit_reinforce")
    if (expire := result.get("expire")) and expire["item_id"] is None:
        expire["item_id"] = identity
    if (expire := result.get("expire")) and (expire["item_id"] != identity or expire["add_type"] != TABLES[kind][2]):
        raise fastapi.HTTPException(422, "Expire ownership mismatch")
    for field in ICON_FIELDS:
        if path := result["item"].get(field):
            try:
                compiler_support.relative_path(path.removeprefix("external/"))
            except ValueError as error:
                raise fastapi.HTTPException(422, str(error)) from error
            if not path.removeprefix("external/").startswith(
                ("assets/image/", "en/assets/image/")
            ) or not path.endswith(".png"):
                raise fastapi.HTTPException(422, "Icon must be a client image PNG path")
    return result


def asset_name(value: str) -> str:
    try:
        path = compiler_support.relative_path(value)
    except ValueError as error:
        raise fastapi.HTTPException(422, str(error)) from error
    if not path.endswith(".png"):
        raise fastapi.HTTPException(422, "Custom assets must use .png")
    return path


# Compatibility exports keep existing callers on the shared PNG implementation.
validate_png = png_validation.validate_png
validate_png_chunk = png_validation.validate_png_chunk
validate_png_pixels = png_validation.validate_png_pixels


def decode_png(value: str, *, crop_source: bool = False) -> bytes:
    """Decode a bounded base64 PNG upload using the shared validator."""
    try:
        return png_validation.decode_png(value, crop_source=crop_source)
    except ValueError as error:
        status = 413 if str(error) == "PNG exceeds 20 MiB" else 422
        raise fastapi.HTTPException(status, str(error)) from error

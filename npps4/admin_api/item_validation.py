"""Typed item editor payloads and source-level integrity checks."""

import base64
import binascii
import collections.abc
import json
import struct
import zlib

import fastapi
import pydantic

from . import github_repo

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
    base_commit_sha: str | None = None
    commit_message: Annotated[str, pydantic.Field(min_length=1, max_length=300)] = "feat(items): update item"
    asset_uploads: dict[str, str] = pydantic.Field(default_factory=dict)
    asset_deletes: list[str] = pydantic.Field(default_factory=list)


class ArchiveEdit(Model):
    archived: bool
    base_commit_sha: str


class RestoreEdit(Model):
    base_commit_sha: str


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
    base_commit_sha: str | None


class MutationResult(Model):
    kind: Kind
    item_id: int
    commit_sha: str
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
                github_repo.validate_path(path.removeprefix("external/"))
            except ValueError as error:
                raise fastapi.HTTPException(422, str(error)) from error
            if not path.removeprefix("external/").startswith(
                ("assets/image/", "en/assets/image/")
            ) or not path.endswith(".png"):
                raise fastapi.HTTPException(422, "Icon must be a client image PNG path")
    return result


def asset_name(value: str) -> str:
    try:
        path = github_repo.validate_path(value)
    except ValueError as error:
        raise fastapi.HTTPException(422, str(error)) from error
    if not path.endswith(".png"):
        raise fastapi.HTTPException(422, "Custom assets must use .png")
    return path


def _require_png(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def validate_png(content: bytes, *, crop_source: bool = False) -> None:
    """Validate the PNG. Only free-crop originals may exceed the item pixel limits."""
    _require_png(
        content.startswith(b"\x89PNG\r\n\x1a\n") and len(content) <= 20 * 1024**2,
        "Expected a PNG image under 20 MiB",
    )
    position = 8
    kinds = []
    compressed = bytearray()
    header = b""
    while position + 12 <= len(content):
        length, kind = struct.unpack_from(">I4s", content, position)
        end = position + 12 + length
        _require_png(end <= len(content), "Truncated PNG chunk")
        payload = content[position + 8 : end - 4]
        _require_png(
            zlib.crc32(kind + payload) == struct.unpack_from(">I", content, end - 4)[0],
            "Invalid PNG CRC",
        )
        if not kinds:
            _require_png(kind == b"IHDR" and length == 13, "Missing PNG IHDR")
            header = payload
            width, height = struct.unpack_from(">II", payload)
            _require_png(0 < width < 2**31 and 0 < height < 2**31, "Invalid PNG dimensions")
            if not crop_source:
                _require_png(max(width, height) <= 8192, "Invalid PNG dimensions")
        validate_png_chunk(kind, payload, kinds, header)
        if kind == b"IDAT":
            compressed.extend(payload)
        _require_png(kind != b"IHDR" or not kinds, "Duplicate PNG IHDR")
        kinds.append(kind)
        position = end
        if kind == b"IEND":
            _require_png(
                length == 0 and position == len(content) and b"IDAT" in kinds,
                "Invalid PNG IEND or missing IDAT",
            )
            validate_png_pixels(header, bytes(compressed), crop_source=crop_source)
            return
    raise ValueError("Missing PNG IEND")


def validate_png_chunk(kind: bytes, payload: bytes, previous: list[bytes], header: bytes) -> None:
    """Check PNG critical chunks, palette bounds and image-data ordering."""
    _require_png(
        all(65 <= character <= 90 or 97 <= character <= 122 for character in kind) and not kind[2] & 32,
        "Invalid PNG chunk type",
    )
    _require_png(kind[0] & 32 or kind in (b"IHDR", b"PLTE", b"IDAT", b"IEND"), "Unknown PNG critical chunk")
    depth, color = header[8:10]
    if kind == b"PLTE":
        _require_png(b"PLTE" not in previous and b"IDAT" not in previous, "Invalid PNG palette ordering")
        _require_png(
            color not in (0, 4) and 0 < len(payload) <= 768 and len(payload) % 3 == 0, "Invalid PNG palette length"
        )
        _require_png(color != 3 or len(payload) // 3 <= 2**depth, "PNG palette exceeds indexed bit depth")
    if kind == b"IDAT":
        _require_png(color != 3 or b"PLTE" in previous, "Indexed PNG requires PLTE before IDAT")
        _require_png(b"IDAT" not in previous or previous[-1] == b"IDAT", "Nonconsecutive PNG IDAT chunks")
    if kind in (b"cHRM", b"gAMA", b"iCCP", b"sBIT", b"sRGB"):
        _require_png(b"PLTE" not in previous and b"IDAT" not in previous, "Invalid PNG color chunk ordering")
    if kind in (b"bKGD", b"hIST", b"tRNS", b"pHYs", b"sPLT"):
        _require_png(b"IDAT" not in previous, "Invalid PNG ancillary chunk ordering")
    if kind == b"hIST" or (color == 3 and kind in (b"bKGD", b"tRNS")):
        _require_png(b"PLTE" in previous, "PNG palette must precede dependent chunks")


def _png_blocks(compressed: bytes) -> collections.abc.Iterator[bytes]:
    """Limit both the inflater output and the unconsumed input copied per call."""
    decoder = zlib.decompressobj()
    try:
        for offset in range(0, len(compressed), 65536):
            pending = compressed[offset : offset + 65536]
            while pending:
                block = decoder.decompress(pending, 256 * 1024)
                _require_png(not decoder.unused_data, "Invalid PNG pixel stream size")
                pending = decoder.unconsumed_tail
                if block:
                    yield block
    except zlib.error as error:
        raise ValueError("Invalid PNG compressed pixels") from error
    _require_png(decoder.eof, "Invalid PNG pixel stream size")


def validate_png_pixels(header: bytes, compressed: bytes, *, crop_source: bool = False) -> None:
    """Check scanline lengths and filters across block and Adam7 pass boundaries."""
    width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", header)
    depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    _require_png(
        color in depths and depth in depths[color] and compression == 0 and filtering == 0 and interlace in (0, 1),
        "Invalid PNG IHDR format",
    )
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    passes = (
        [(0, 0, 1, 1)]
        if interlace == 0
        else [
            (0, 0, 8, 8),
            (4, 0, 8, 8),
            (0, 4, 4, 8),
            (2, 0, 4, 4),
            (0, 2, 2, 4),
            (1, 0, 2, 2),
            (0, 1, 1, 2),
        ]
    )
    rows = []
    for start_x, start_y, step_x, step_y in passes:
        columns = max(0, (width - start_x + step_x - 1) // step_x)
        count = max(0, (height - start_y + step_y - 1) // step_y)
        if columns and count:
            rows.append((1 + (columns * channels * depth + 7) // 8, count))
    if not crop_source:
        expected = sum(size * count for size, count in rows)
        _require_png(expected <= 64 * 1024**2, "PNG decoded image exceeds 64 MiB")
    blocks = _png_blocks(compressed)
    block = b""
    for size, count in rows:
        remaining = size * count
        while remaining:
            if not block:
                block = next(blocks, b"")
                _require_png(block, "Invalid PNG pixel stream size")
            length = min(len(block), remaining)
            # Each pass ends on a row boundary, so the remainder locates the next filter byte.
            filters = block[remaining % size : length : size]
            _require_png(max(filters, default=0) <= 4, "Invalid PNG scanline filter")
            remaining -= length
            block = block[length:]
    _require_png(not block and not next(blocks, None), "Invalid PNG pixel stream size")


def decode_png(value: str, *, crop_source: bool = False) -> bytes:
    """Decode a bounded base64 PNG upload and validate its pixel stream."""
    if len(value) > 28 * 1024**2:
        raise fastapi.HTTPException(413, "PNG exceeds 20 MiB")
    try:
        content = base64.b64decode(value, validate=True)
        if len(content) > 20 * 1024**2:
            raise fastapi.HTTPException(413, "PNG exceeds 20 MiB")
        validate_png(content, crop_source=crop_source)
        return content
    except (ValueError, binascii.Error, struct.error) as error:
        raise fastapi.HTTPException(422, str(error)) from error

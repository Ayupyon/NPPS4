"""Apply per-unit gameplay edits to an independently populated database."""

import itertools
import sqlite3

from . import compiler_support as common

from typing import Any

STAT_COLUMNS = ("hp", "smile", "pure", "cool")
SKILL_COLUMNS = (
    "trigger_value",
    "activation_rate",
    "effect_value",
    "discharge_time",
    "trigger_limit",
)


def rows_for(database: sqlite3.Connection, table: str, key: str, identity: int) -> list[dict]:
    """Read a master's rows in primary-key order."""
    columns = common.table_columns(database, table)
    ordering = ", ".join(map(common.quote, columns))
    cursor = database.execute(
        f"SELECT * FROM {common.quote(table)} WHERE {common.quote(key)} = ? ORDER BY {ordering}",
        (identity,),
    )
    return [dict(zip(columns, row, strict=True)) for row in cursor]


def insert(database: sqlite3.Connection, table: str, row: dict) -> None:
    """Insert one cloned native row using bound values."""
    columns = ", ".join(map(common.quote, row))
    values = ", ".join("?" for _ in row)
    database.execute(
        f"INSERT INTO {common.quote(table)} ({columns}) VALUES ({values})",
        tuple(row.values()),
    )


def next_identity(database: sqlite3.Connection, table: str, key: str) -> int:
    """Allocate a deterministic unused native master ID."""
    return database.execute(f"SELECT COALESCE(MAX({common.quote(key)}), 0) + 1 FROM {common.quote(table)}").fetchone()[
        0
    ]


def update_unit(database: sqlite3.Connection, identity: int, values: dict) -> None:
    """Update only this unit's native master row."""
    if values:
        assignments = ", ".join(f"{common.quote(key)} = ?" for key in values)
        database.execute(
            f"UPDATE unit_m SET {assignments} WHERE unit_id = ?",
            (*values.values(), identity),
        )


def apply_stats(database: sqlite3.Connection, unit: dict, changes: dict) -> None:
    """Shift ordinary and limit growth together by updating maximum stats."""
    values = {
        f"{name}_max": changes[f"stat.{index}"] for index, name in enumerate(STAT_COLUMNS) if f"stat.{index}" in changes
    }
    update_unit(database, unit["unit_id"], values)
    unit.update(values)


def growth_values(unit: dict, rows: list[dict]) -> list[list[int]]:
    """Convert native offsets to the absolute editor values."""
    return [[unit[f"{name}_max"] - row[f"{name}_diff"] for name in STAT_COLUMNS] for row in rows]


def edit_growth(base: list[list[int]], growth: dict) -> list[list[int]]:
    """Match the editor's original, anchor interpolation and manual modes."""
    if growth["mode"] == "original":
        return [row[:] for row in base]
    result = [row[:] for row in base]
    edits = growth["edits"]
    anchors = set()
    for key, value in edits.items():
        mode, level, column = key.split(".")
        if mode == "custom":
            result[int(level) - 1][int(column)] = int(value)
            anchors.add((int(level), int(column)))
    levels = growth["levels"]
    for left, right in itertools.pairwise(levels):
        for column in range(4):
            if (left, column) not in anchors and (right, column) not in anchors:
                continue
            start, end = result[left - 1][column], result[right - 1][column]
            span = right - left
            for level in range(left + 1, right):
                numerator = start * span + (end - start) * (level - left)
                result[level - 1][column] = (2 * numerator + span) // (2 * span)
    if growth["mode"] == "manual":
        for key, value in edits.items():
            mode, level, column = key.split(".")
            if mode == "manual":
                result[int(level) - 1][int(column)] = int(value)
    return result


def copy_growth_rows(
    database: sqlite3.Connection,
    table: str,
    key: str,
    identity: int,
    source: list[dict],
    values: list[list[int]],
    unit: dict,
) -> None:
    """Clone a curve, preserving all non-stat fields and adjusting offsets."""
    for row, stats in zip(source, values, strict=True):
        clone = dict(row)
        clone[key] = identity
        for name, value in zip(STAT_COLUMNS, stats, strict=True):
            clone[f"{name}_diff"] = unit[f"{name}_max"] - value
        insert(database, table, clone)


def apply_growth(database: sqlite3.Connection, unit: dict, growth: dict | None) -> int | None:
    """Isolate changed ordinary and limit rows and return the limit curve ID."""
    ordinary = rows_for(
        database,
        "unit_level_up_pattern_m",
        "unit_level_up_pattern_id",
        unit["unit_level_up_pattern_id"],
    )
    if not ordinary:
        common.require(growth is None, f"Unit {unit['unit_id']} has no native growth pattern")
        return None
    limit_capable = len(ordinary) == 100 and unit["rarity"] == 4
    curve = growth["curve"] if growth else 1
    limit = rows_for(database, "unit_level_limit_pattern_m", "unit_level_limit_id", curve) if limit_capable else []
    common.require(not limit_capable or len(limit) == 401, "Missing limit growth curve")
    base = growth_values(unit, ordinary) + growth_values(unit, limit[1:])
    if growth is None:
        return curve if limit_capable else None
    common.require(
        len(base) == growth["levels"][-1],
        f"Unit {unit['unit_id']}: growth cap does not match native pattern",
    )
    edited = edit_growth(base, growth)
    count = len(ordinary)
    if edited[:count] != base[:count]:
        identity = next_identity(database, "unit_level_up_pattern_m", "unit_level_up_pattern_id")
        copy_growth_rows(
            database,
            "unit_level_up_pattern_m",
            "unit_level_up_pattern_id",
            identity,
            ordinary,
            edited[:count],
            unit,
        )
        update_unit(database, unit["unit_id"], {"unit_level_up_pattern_id": identity})
    # Level 100 is present in both native tables, so a changed boundary also
    # needs its own limit curve even when levels 101 onward are unchanged.
    if limit_capable and edited[count - 1 :] != base[count - 1 :]:
        identity = next_identity(database, "unit_level_limit_m", "unit_level_limit_id")
        insert(
            database,
            "unit_level_limit_m",
            {
                "unit_level_limit_id": identity,
                "unit_level_limit_group_id": 1,
                "enhanced_max_level": 500,
                "weight": 1,
            },
        )
        copy_growth_rows(
            database,
            "unit_level_limit_pattern_m",
            "unit_level_limit_id",
            identity,
            limit,
            [edited[count - 1], *edited[count:]],
            unit,
        )
        return identity
    return curve if limit_capable else None


def apply_skill(database: sqlite3.Connection, unit: dict, record: dict, changes: dict) -> None:
    """Clone a selected skill and its levels when this unit changes it."""
    skill_changes = {key: value for key, value in changes.items() if key.startswith("skill.")}
    template = record.get("skillTemplate")
    if template is None and not skill_changes:
        return
    original_id = unit["default_unit_skill_id"]
    selected_id = template["sid"] if template is not None else original_id
    if not selected_id:
        common.require(not skill_changes, "Skill edits require a selected skill")
        update_unit(database, unit["unit_id"], {"default_unit_skill_id": None})
        return
    source = rows_for(database, "unit_skill_m", "unit_skill_id", selected_id)
    common.require(len(source) == 1, f"Missing skill template {selected_id}")
    skill = source[0]
    originals = rows_for(database, "unit_skill_m", "unit_skill_id", original_id) if original_id else []
    if originals:
        skill["name"], skill["name_en"] = originals[0]["name"], originals[0]["name_en"]
    identity = next_identity(database, "unit_skill_m", "unit_skill_id")
    skill["unit_skill_id"] = identity
    insert(database, "unit_skill_m", skill)
    for row in rows_for(database, "unit_skill_level_m", "unit_skill_id", selected_id):
        row["unit_skill_id"] = identity
        for column, name in enumerate(SKILL_COLUMNS):
            key = f"skill.{row['skill_level']}.{column}"
            if key in skill_changes:
                row[name] = skill_changes[key]
        insert(database, "unit_skill_level_m", row)
    update_unit(database, unit["unit_id"], {"default_unit_skill_id": identity})


def apply_leader(database: sqlite3.Connection, unit: dict, changes: dict) -> None:
    """Clone leader definitions and extras when this unit changes them."""
    if "rate" not in changes and not any(key.startswith("extra.") for key in changes):
        return
    original_id = unit["default_leader_skill_id"]
    leaders = rows_for(database, "unit_leader_skill_m", "unit_leader_skill_id", original_id)
    common.require(len(leaders) == 1, f"Unit {unit['unit_id']} has no leader skill")
    identity = next_identity(database, "unit_leader_skill_m", "unit_leader_skill_id")
    leader = leaders[0]
    leader["unit_leader_skill_id"] = identity
    leader["effect_value"] = changes.get("rate", leader["effect_value"])
    insert(database, "unit_leader_skill_m", leader)
    for index, extra in enumerate(rows_for(database, "unit_leader_skill_extra_m", "unit_leader_skill_id", original_id)):
        extra["unit_leader_skill_id"] = identity
        extra["effect_value"] = changes.get(f"extra.{index}", extra["effect_value"])
        insert(database, "unit_leader_skill_extra_m", extra)
    update_unit(database, unit["unit_id"], {"default_leader_skill_id": identity})


def custom_asset_path(identity: int, slot: str) -> str:
    """Return the client asset name used by a custom artwork slot."""
    return f"assets/image/units/custom/{identity}/{slot}.png"


def apply_custom_skill(database: sqlite3.Connection, unit: dict, record: dict) -> None:
    """Give a custom unit its own selected skill and level definitions."""
    selected = record["sid"]
    if not selected:
        update_unit(database, unit["unit_id"], {"default_unit_skill_id": None})
        return
    unit["default_unit_skill_id"] = None
    apply_skill(database, unit, {"skillTemplate": {"sid": selected}}, record["changes"])
    if record["skillName"].strip():
        database.execute(
            "UPDATE unit_skill_m SET name = ?, name_en = NULL WHERE unit_skill_id = "
            "(SELECT default_unit_skill_id FROM unit_m WHERE unit_id = ?)",
            (record["skillName"].strip(), unit["unit_id"]),
        )


def apply_custom_leader(database: sqlite3.Connection, unit: dict, record: dict) -> None:
    """Create independent leader and optional member-tag bonus definitions."""
    effect = record["lead"]
    if not effect:
        update_unit(database, unit["unit_id"], {"default_leader_skill_id": None})
        return
    identity = next_identity(database, "unit_leader_skill_m", "unit_leader_skill_id")
    insert(
        database,
        "unit_leader_skill_m",
        {
            "unit_leader_skill_id": identity,
            "leader_skill_effect_type": effect,
            "effect_value": record["changes"].get("rate", 0),
            "name_string_key": None,
            "release_tag": None,
            "_encryption_release_id": None,
        },
    )
    if record["bonusTag"]:
        insert(
            database,
            "unit_leader_skill_extra_m",
            {
                "unit_leader_skill_id": identity,
                "member_tag_id": record["bonusTag"],
                "leader_skill_effect_type": record["bonusColor"],
                "effect_value": record["changes"].get("extra.0", 0),
            },
        )
    update_unit(database, unit["unit_id"], {"default_leader_skill_id": identity})


def add_custom_unit(
    database: sqlite3.Connection,
    catalog: Any,
    identity: int,
    record: dict,
    next_card_id: int,
) -> int | None:
    """Clone the selected native template and attach independent custom assets."""
    unit = dict(catalog.official[record["baseId"]])
    awakened_slot = "awakened" if "awakened" in record["art"] else "main"
    normal_asset = custom_asset_path(identity, "main")
    awakened_asset = custom_asset_path(identity, awakened_slot)
    normal_navi = next_identity(database, "unit_navi_asset_m", "unit_navi_asset_id")
    for navi_id, asset in (
        (normal_navi, normal_asset),
        (normal_navi + 1, awakened_asset),
    ):
        insert(
            database,
            "unit_navi_asset_m",
            {
                "unit_navi_asset_id": navi_id,
                "unit_navi_asset": asset,
                "unit_navi_asset_en": None,
                "release_tag": None,
                "_encryption_release_id": None,
            },
        )
    unit.update(
        unit_id=identity,
        unit_number=identity,
        name=record["name"].strip(),
        name_en=None,
        eponym=record["title"].strip(),
        eponym_en=None,
        normal_card_id=next_card_id,
        rank_max_card_id=next_card_id + 1,
        normal_icon_asset=normal_asset,
        normal_icon_asset_en=None,
        rank_max_icon_asset=awakened_asset,
        rank_max_icon_asset_en=None,
        normal_unit_navi_asset_id=normal_navi,
        rank_max_unit_navi_asset_id=normal_navi + 1,
    )
    kind = record.get("kind", 1)
    unit.update(
        rank_min=2 if record["awakenedOnly"] else 1,
        rank_max=1 if kind in (4, 7) else 2,
    )
    insert(database, "unit_m", unit)
    apply_stats(database, unit, record["changes"])
    curve = apply_growth(database, unit, record["growth"])
    apply_custom_skill(database, unit, record)
    apply_custom_leader(database, unit, record)
    return curve


def apply(database: sqlite3.Connection, catalog: Any) -> dict[int, int]:
    """Apply native changes and return authoritative per-unit limit curves."""
    mappings = {}
    with database:
        for identity, baseline in sorted(catalog.official.items()):
            record = catalog.overrides.get(identity, {})
            unit = dict(baseline)
            changes = record.get("changes", {})
            if not unit["unit_level_up_pattern_id"]:
                common.require(
                    not changes and not record.get("skillTemplate") and not record.get("growth"),
                    f"Unit {identity} has no native gameplay definition to override",
                )
            apply_stats(database, unit, changes)
            curve = apply_growth(database, unit, record.get("growth"))
            if curve is not None:
                mappings[identity] = curve
            apply_skill(database, unit, record, changes)
            apply_leader(database, unit, changes)
        # Custom card IDs occupy a separate high-numbered namespace. The client
        # overlay must check these against its installed card master at load time.
        used_cards = {
            value for row in database.execute("SELECT normal_card_id, rank_max_card_id FROM unit_m") for value in row
        }
        card_id = 1000001
        for identity, record in sorted(catalog.custom.items()):
            while card_id in used_cards or card_id + 1 in used_cards:
                card_id += 2
            common.require(card_id + 1 <= 2147483647, "Custom card ID space exhausted")
            curve = add_custom_unit(database, catalog, identity, record, card_id)
            if curve is not None:
                mappings[identity] = curve
            used_cards.update((card_id, card_id + 1))
            card_id += 2
    return mappings

"""Update indexed unit cards and editor documents after native compilation."""

import sqlite3

from . import native_unit_overrides as native_overrides

from typing import Any


def effective_card(
    database: sqlite3.Connection,
    source: dict,
    unit: dict,
    record: dict,
    limit_id: int | None,
    *,
    custom: bool,
) -> dict:
    """Reflect native gameplay edits in the administration card summary."""
    card = dict(source)
    if custom:
        card.update(
            id=unit["unit_id"],
            no=unit["unit_number"],
            who=0,
            name=unit["name"],
            title=unit["eponym"],
            en=None,
            rank=unit["rank_min"],
            icon=unit["normal_icon_asset"],
            art=[unit["normal_card_id"], unit["rank_max_card_id"]],
            tag=[],
            album=[],
            team="",
            sub="",
            year="",
        )
        if record["awakenedOnly"] and len(card["stats"]) > 1:
            card["stats"] = [card["stats"][0], card["stats"][-1]]
    if not custom and not any(record.get(key) for key in ("changes", "growth", "skillTemplate")):
        return card

    card["pattern"] = unit["unit_level_up_pattern_id"]
    card["sid"] = unit["default_unit_skill_id"]
    skill = native_overrides.rows_for(database, "unit_skill_m", "unit_skill_id", card["sid"]) if card["sid"] else []
    if skill:
        card.update(
            skill=skill[0]["name"],
            trigger=skill[0]["trigger_type"],
            effect=skill[0]["skill_effect_type"],
            skillCap=skill[0]["max_level"],
        )
    else:
        card.update(skill="", trigger=0, effect=-1, skillCap=0)
    card["lid"] = unit["default_leader_skill_id"]
    leader = (
        native_overrides.rows_for(database, "unit_leader_skill_m", "unit_leader_skill_id", card["lid"])
        if card["lid"]
        else []
    )
    if leader:
        card.update(lead=leader[0]["leader_skill_effect_type"], rate=leader[0]["effect_value"])
        extras = native_overrides.rows_for(database, "unit_leader_skill_extra_m", "unit_leader_skill_id", card["lid"])
        card["extra"] = [[row["member_tag_id"], row["leader_skill_effect_type"], row["effect_value"]] for row in extras]
    else:
        card.update(lead=0, rate=0, extra=[])

    statistics = []
    for original in card["stats"]:
        level = original[0]
        table, key, identity = (
            (
                "unit_level_up_pattern_m",
                "unit_level_up_pattern_id",
                unit["unit_level_up_pattern_id"],
            )
            if level <= 100
            else ("unit_level_limit_pattern_m", "unit_level_limit_id", limit_id)
        )
        row = database.execute(
            f"SELECT hp_diff, smile_diff, pure_diff, cool_diff FROM {table} WHERE {key} = ? AND unit_level = ?",
            (identity, level),
        ).fetchone()
        if row:
            statistics.append(
                [
                    level,
                    *[
                        unit[f"{name}_max"] - value
                        for name, value in zip(native_overrides.STAT_COLUMNS, row, strict=True)
                    ],
                ]
            )
        else:
            statistics.append(original)
    # The catalog's growth offsets are relative to unit_m's maximum stats.
    # Keep the final row as that base even if a growth edit changes its level.
    statistics[-1] = [
        statistics[-1][0],
        *[unit[f"{name}_max"] for name in native_overrides.STAT_COLUMNS],
    ]
    card["stats"] = statistics
    return card


def search_text(card: dict, catalog: Any, metadata: dict) -> str:
    """Combine display names, translations, identifiers and tags for search."""
    person = str(card.get("who", ""))
    identity = str(card["id"])
    skill = str(card.get("sid") or "")
    terms = [
        str(value)
        for value in (
            card["id"],
            card.get("no"),
            card.get("name"),
            card.get("title"),
            card.get("en"),
            card.get("skill"),
            card.get("team"),
            card.get("sub"),
            catalog.aliases.get(person, ""),
            *metadata.get("people", {}).get(person, []),
            metadata.get("zh", {}).get("people", {}).get(person, ""),
            metadata.get("zh", {}).get("titles", {}).get(identity, ""),
            metadata.get("zh", {}).get("skills", {}).get(skill, ""),
            metadata.get("en", {}).get("skills", {}).get(skill, ""),
        )
        if value is not None
    ]
    for tag in card.get("tag", []):
        for names in (
            metadata.get("tags", {}),
            metadata.get("zh", {}).get("tags", {}),
            metadata.get("en", {}).get("tags", {}),
        ):
            terms.append(str(names.get(str(tag), "")))
    return " ".join(terms).casefold()


def add_editor_tables(
    database: sqlite3.Connection,
    documents: dict,
    card: dict,
    source: dict,
    record: dict,
    limit_id: int | None,
    *,
    custom: bool,
) -> None:
    """Include newly allocated curves and skills in the editor's lookup tables."""
    pattern_id = str(card["pattern"])
    if pattern_id not in documents["growth"]:
        rows = native_overrides.rows_for(
            database,
            "unit_level_up_pattern_m",
            "unit_level_up_pattern_id",
            card["pattern"],
        )
        documents["growth"][pattern_id] = [
            [row[f"{name}_diff"] for name in native_overrides.STAT_COLUMNS] for row in rows
        ]
    if limit_id is not None and str(limit_id) not in documents["limitGrowth"]:
        rows = native_overrides.rows_for(database, "unit_level_limit_pattern_m", "unit_level_limit_id", limit_id)
        documents["limitGrowth"][str(limit_id)] = [
            [row[f"{name}_diff"] for name in native_overrides.STAT_COLUMNS] for row in rows
        ]
    if card["sid"] and str(card["sid"]) not in documents["skillLevels"]:
        rows = native_overrides.rows_for(database, "unit_skill_level_m", "unit_skill_id", card["sid"])
        columns = (*native_overrides.SKILL_COLUMNS, "grant_exp")
        documents["skillLevels"][str(card["sid"])] = [[row[column] for column in columns] for row in rows]
        source_skill = record["sid"] if custom else source.get("sid") or (record.get("skillTemplate") or {}).get("sid")
        for language in ("zh", "en"):
            names = documents[language]["skills"]
            translation = (
                record["skillName"].strip() if custom and record["skillName"].strip() else names.get(str(source_skill))
            )
            if translation:
                names[str(card["sid"])] = translation
    rules = documents["editor-rules"]
    if card["sid"] and str(card["sid"]) not in rules["skills"]:
        selected_skill = record["sid"] if custom else (record.get("skillTemplate") or {}).get("sid", source.get("sid"))
        rules["skills"][str(card["sid"])] = rules["skills"][str(selected_skill)]
    growth = documents["growth"][pattern_id]
    cap = 99 + len(documents["limitGrowth"][str(limit_id)]) if limit_id else len(growth)
    rules["units"][str(card["id"])] = [
        card["sid"] or 0,
        card["rarity"],
        card["kind"],
        cap,
        [1 + max(column) for column in zip(*growth)],
        len(card["extra"]) if card["lead"] else -1,
    ]

"""One mission reward per successful live; published, rounded category probabilities."""

import json
import pathlib
import secrets

from ..config import config

GRADES = ("SSS", "SS", "S", "A", "B", "C")


def _read_table(directory: pathlib.Path) -> dict:
    path = directory / "team_duty_mission_drops.json"
    return json.loads(path.read_bytes()) if path.is_file() else {}


_table_directory = config.event_directory().resolve()
TABLE = _read_table(_table_directory)


def refresh_table() -> None:
    global _table_directory
    directory = config.event_directory().resolve()
    if directory != _table_directory:
        table = _read_table(directory)
        TABLE.clear()
        TABLE.update(table)
        _table_directory = directory


def select_category(difficulty: int, grade: str, roll: int) -> str:
    refresh_table()
    if not 0 <= roll < TABLE["total_weight"]:
        raise ValueError("mission reward roll out of range")
    for category, weight in zip(TABLE["categories"], TABLE["rows"][str(difficulty)][grade]["weights"]):
        if roll < weight:
            return category
        roll -= weight
    raise ValueError("mission reward weights do not sum to the roll range")


def draw(difficulty: int, grade: str, version: str) -> dict | None:
    refresh_table()
    if version == "none" or grade == "D":
        return None
    if version != TABLE["version"] or grade not in GRADES:
        raise ValueError("unknown mission reward table or grade")
    category = select_category(difficulty, grade, secrets.randbelow(TABLE["total_weight"]))
    if category in TABLE["pools"]:
        return dict(type="UNIT", id=secrets.choice(TABLE["pools"][category]), amount=1)
    if category == "ticket":
        return dict(type="ITEM", id=1, amount=1)
    amount = TABLE["quantities"][str(difficulty)][category][GRADES.index(grade)]
    return dict(
        type="GAME_COIN" if category == "coins" else "SOCIAL_POINT", id=3 if category == "coins" else 2, amount=amount
    )

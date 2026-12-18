"""One mission reward per successful live; published, rounded category probabilities."""

import json
import secrets

from ..config import config

_table_path = config.event_directory() / "team_duty_mission_drops.json"
TABLE = json.loads(_table_path.read_bytes()) if _table_path.is_file() else {}
GRADES = ("SSS", "SS", "S", "A", "B", "C")


def select_category(difficulty: int, grade: str, roll: int) -> str:
    if not 0 <= roll < TABLE["total_weight"]:
        raise ValueError("mission reward roll out of range")
    for category, weight in zip(TABLE["categories"], TABLE["rows"][str(difficulty)][grade]["weights"]):
        if roll < weight:
            return category
        roll -= weight
    raise ValueError("mission reward weights do not sum to the roll range")


def draw(difficulty: int, grade: str, version: str) -> dict | None:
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

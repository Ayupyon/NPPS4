"""Per-song support for the six-effect MF template. All draws are made once at liveStart."""

import random

# effect, native bonus ID, original ef_812 sprite, friend value, schoolmate value
EFFECTS = {
    "box": (9, 0, 1, 1),
    "coin": (1, 9, 50, 25),
    "perfect": (8, 17, 2, 1),
    "score": (5, 15, 10, 5),
    "skill": (6, 18, 10, 5),
    "heal": (4, 11, 30, 15),
    "pt": (3, 10, 10, 5),
}
LEGACY_EFFECTS = ("box", "coin", "perfect", "score", "skill", "heal")
WEIGHTS = {"coin": 102, "box": 95, "score": 73, "skill": 73, "perfect": 30, "pt": 27}
BOXES = {"gold": (12, 3, "金"), "silver": (13, 2, "银"), "bronze": (14, 1, "铜")}
ACADEMY_UNITS = (1, 2, 3, 4, 5, 6, 7, 8, 9)


def draw(
    count: int, rate: int, friends: list[dict], total_hp: int, rng: random.Random, *, weighted: bool = False
) -> list[dict | None]:
    remaining = list(WEIGHTS if weighted else LEGACY_EFFECTS)
    slots = []
    for _ in range(count):
        if rng.randrange(100) >= rate:
            slots.append(None)
            continue
        if weighted:
            effect = rng.choices(remaining, weights=[WEIGHTS[key] for key in remaining], k=1)[0]
        else:
            effect = rng.choice(remaining)
        remaining.remove(effect)
        friend = bool(friends) and (rng.randrange(3) < 2 if weighted else rng.choice((True, False)))
        if friend:
            person = rng.choice(friends)
            name, center = person["name"], person["center_unit_info"]
        else:
            name = "学院生"
            center = {"unit_id": rng.choice(ACADEMY_UNITS), "rank": 1, "display_rank": 1, "is_rank_max": False}
        bonus_id, sprite, strong, normal = EFFECTS[effect]
        value = strong if friend else normal
        rarity = 2 if friend else 1
        slot = {"effect": effect, "value": value}
        parameter = value
        if effect == "box":
            if weighted:
                grade = rng.choices(("bronze", "silver", "gold"), weights=(72, 18, 5), k=1)[0]
            else:
                grade = rng.choice(tuple(BOXES))
            sprite, rarity, label = BOXES[grade]
            slot["grade"] = grade
            description = f"演唱会成功后额外获得一个{label}奖励箱！"
        elif effect == "heal":
            # The native HP model accepts points. Fractional HP rounds upward.
            parameter = (total_hp * value + 99) // 100
            description = f"恢复最大体力的{value}%！"
        elif effect == "perfect":
            description = f"获得{value}次超级判定！"
        else:
            parameter = (100 + value) / 100
            label = {"coin": "获得金币", "score": "点击得分", "skill": "特技发动概率", "pt": "活动点数"}[effect]
            description = f"{label}提高{value}%！"
        slot["bonus"] = dict(
            bonus_id=bonus_id,
            bonus_param=parameter,
            guest_bonus_rarity=rarity,
            guest_bonus_asset=f"asset://assets/flash/ui/event/img/ef_812_{sprite:03d}.png.imag",
            description=description,
            friend_status=int(friend),
            user_info={"name": name},
            center_unit_info=center,
        )
        slots.append(slot)
    return slots

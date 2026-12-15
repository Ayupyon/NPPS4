"""CF native data shapes read from the retained 0.5.20 Lua/DB.

The game endpoints supply the shared live/unit/achievement data. Runtime scene
and device acceptance remain separate from serializer and transport tests.
"""

from . import config
from . import engine

BONUS = dict(skill=2010, score=2020, perfect_support=2030, exp=3010, coin=3020, pt=3030, drop=3043, lp=3050, gold=3060)
RARITY = dict(bronze=1, silver=2, gold=3)
CONDITION = dict(score_s=(1000, 1), full_combo=(2000, 1), full_hp=(4000, 100))


def bonus(effect: str, value: int) -> dict:
    if effect not in BONUS:
        raise engine.CFError("bonus has no native CF mapping")
    parameter = 3 if effect == "gold" else value if effect in ("perfect_support", "lp") else (100 + value) / 100
    return dict(bonus_type=BONUS[effect], bonus_param=parameter)


def mission(data: dict) -> dict:
    kind, parameter = CONDITION[data["condition"]]
    return dict(
        type=kind,
        param=parameter,
        asset_name=data["asset_name"],
        achieved=data.get("achieved", False),
        **bonus(data["effect"], data["value"])
    )


def binding(view: dict) -> dict:
    return dict(
        cf_session_id=view["session_id"], cf_round=view["round"], cf_continue_index=view["current"].get("continues", 0)
    )


def info(event: config.Event, status: dict) -> dict:
    session = status.get("session")
    state = session["state"] if session else None
    return dict(
        base_info=dict(
            event_id=event.event_id,
            max_round=5,
            event_point=status["pt"],
            total_event_point=status["pt"],
            asset_bgm_id=event.bgm_id,
        ),
        challenge_status=dict(
            should_retire=False, should_proceed=state in ("waiting", "playing"), should_finalize=state == "ready"
        ),
        cf_course_ids=[c.course_id for c in event.courses],
        cf_lp_factors=event.lp_factors,
        cf_score_ranking=event.score_ranking,
        cf_revision=event.revision,
        **(binding(session) if session else {})
    )


def accumulated(rounds: list[dict]) -> dict:
    counts = {grade: 0 for grade in RARITY}
    for row in rounds:
        for drop in row["drops"]:
            counts[drop["grade"]] += 1
    return dict(
        player_exp=sum(r["earned"]["exp"] for r in rounds),
        game_coin=sum(r["earned"]["coin"] for r in rounds),
        event_point=sum(r["earned"]["pt"] for r in rounds),
        reward_rarity_list=[dict(rarity=number, amount=counts[grade]) for grade, number in RARITY.items()],
    )


def intermission(event: config.Event, view: dict) -> dict:
    current = view["current"]
    previous = view["rounds"][-1] if view["rounds"] else {}
    challenge = dict(
        round=view["round"],
        course_id=view["course_id"],
        use_lp=event.course(view["course_id"]).lp,
        live_info=dict(live_difficulty_id=current["song"]["live_difficulty_id"]),
        slot_info=[dict(unit_id=g["unit_id"], **bonus(g["effect"], g["value"])) for g in current["guests"]],
        mission_info=[mission(m) for m in current["missions"]],
        accumulated_reward_info=accumulated(view["rounds"]),
        event_challenge_previous_item_ids=[a["item_id"] for a in previous.get("arrangements", [])],
    )
    return dict(challenge_info=challenge, **binding(view))


def round_rewards(event: config.Event, row: dict, course_id: int, round_number: int) -> dict:
    sources = {name: [] for name in ("live_clear", "live_score", "live_combo")}
    for drop in row["drops"]:
        if drop["source"] in sources:
            sources[drop["source"]].append(RARITY[drop["grade"]])
    return dict(
        player_exp=row["earned"]["exp"],
        game_coin=row["earned"]["coin"],
        event_point=row["earned"]["pt"],
        base_event_point=event.course(course_id).base_pt[round_number - 1] * row["lp_factor"],
        reward_rarity_list=sources,
    )

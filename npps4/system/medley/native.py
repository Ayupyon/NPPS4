"""Serialization shared by the native festival endpoints."""

from ... import util
from .. import live_model
from .. import marathon
from . import config
from . import engine
from . import missions
from . import tables


async def preview_rewards(context, prizes) -> list[dict]:
    types = dict(
        coin="GAME_COIN", social="SOCIAL_POINT", loveca="LOVECA", unit="UNIT", item="ITEM", recovery="RECOVER_LP_ITEM"
    )
    return await marathon.preview_items(
        context, [dict(type=types[r.kind], id=r.item_id, amount=r.amount) for r in prizes]
    )


async def home_rewards(context, event: config.Event) -> dict:
    points = {}
    for reward in event.rewards:
        points.setdefault(reward.threshold, []).append(reward)
    rankings = {"pt": {}, "score": {}}
    for tier in event.rank_rewards:
        rankings[tier.metric].setdefault((tier.first, tier.last), []).append(tier.reward)
    preview = {
        "event_point": [
            dict(point_count=count, reward_list=await preview_rewards(context, points[count]))
            for count in sorted(points)
        ]
    }
    for metric, field in (("pt", "event_ranking"), ("score", "live_ranking")):
        preview[field] = [
            dict(rank_from=first, rank_to=last, reward_list=await preview_rewards(context, prizes))
            for (first, last), prizes in sorted(rankings[metric].items())
        ]
    return preview


def set_list(view: dict, rules: config.Rules, current: config.Rules | None = None) -> dict:
    price_rules = current if current and current.version in config.DISCOUNTED_VERSIONS else rules
    return dict(
        mf_session_id=view["session_id"],
        live_track_ids=[s["track_id"] for s in view["songs"]],
        reset_setlist_number=view["rerolls"],
        max_reset_setlist=rules.reroll_limit,
        next_reset_setlist_cost=dict(cost_type=3, cost_value=price_rules.reroll_cost),
    )


def live_start(view: dict, skill: bool) -> dict:
    bonuses = []
    # IDs from event_festival_item_m. Percentage effects use a multiplier;
    # PERFECT support uses a number of judgements.
    bonus_ids = {"exp": 2, "pt": 3, "score": 5, "skill": 6, "perfect_support": 8, "drop": 10, "guest": 11}
    for item in view["arrangements"]:
        effect, value = item["effect"], item["value"]
        if effect not in bonus_ids:
            raise engine.MFError("arrangement has no native mapping")
        param = value if effect in ("perfect_support", "guest") else (100 + value) / 100
        bonuses.append(dict(bonus_id=bonus_ids[effect], bonus_param=param))

    def entry(song: dict, guest: dict | None = None, *, main=True) -> dict:
        notes = view["chart_notes"][str(song["live_setting_id"])]
        live_info = live_model.LiveInfoWithNotes(
            live_difficulty_id=song["live_difficulty_id"], notes_list=notes
        ).model_dump()
        live_info["live_setting_id"] = song["live_setting_id"]
        row = dict(
            live_info=live_info,
            deck_info=dict(view["deck"]["native_deck_info"], prepared_hp_damage=0),
            item_bonus_list=bonuses,
        )
        if guest:
            row["guest_bonus"] = guest["bonus"]
            if guest["effect"] == "heal":
                # The client selects this record at full HP. Keep the same category
                # and speaker, with zero healing and no second random effect.
                row["sub_guest_bonus"] = dict(guest["bonus"], bonus_param=0, description="体力已满！")
        if main and view.get("mission_bonus"):
            row["mission_bonus_list"] = [missions.bonus_wire(view["mission_bonus"])]
        return row

    limits = [0, *engine.chart_rank_limits(view["songs"], "score_limits")]
    guests = view.get("song_guests", [None] * len(view["songs"]))
    return dict(
        mf_session_id=view["session_id"],
        live_list=[entry(song, guest) for song, guest in zip(view["songs"], guests, strict=True)],
        encore_live_list=[
            {
                **entry(song, main=False),
                "difficulty": song["difficulty"],
                **({"asset_background_id": song["asset_background_id"]} if "asset_background_id" in song else {}),
            }
            for song in view["encore_live_list"]
        ],
        rank_info=[
            dict(rank=5 - i, rank_min=v, rank_max=limits[i + 1] - 1 if i < 4 else 0) for i, v in enumerate(limits)
        ],
        energy_full_time=view["charge"]["after_user_info"]["energy_full_time"],
        over_max_energy=view["charge"]["after_user_info"]["over_max_energy"],
        available_live_resume=True,
        can_activate_effect=True,
        no_skill=not skill,
        lp_factor=view["lp_factor"],
    )


async def mission_item(context, reward):
    types = {
        3000: "GAME_COIN",
        3001: "LOVECA",
        3002: "SOCIAL_POINT",
        1001: "UNIT",
        3006: "EXCHANGE_POINT",
        8000: "RECOVER_LP_ITEM",
    }
    return (
        await marathon.preview_items(
            context, [dict(type=types[reward["add_type"]], id=reward["item_id"], amount=reward["amount"])]
        )
    )[0]


async def assigned_mission(context, current, now):
    status = missions.wire(current, now)
    if current["first"]:
        status["first_clear_bonus"]["reward_list"] = [await mission_item(context, current["reward"])]
    else:
        status["clear_bonus"]["bonus_list"] = [missions.bonus_wire(current["reward"])]
    return status


async def mission(service: engine.Engine, package: config.Package) -> dict:
    status, _ = await mission_view(service, package, announce=False)
    return status


async def mission_view(service: engine.Engine, package: config.Package, *, announce: bool) -> tuple[dict, bool]:
    """Only result and home responses present an assignment. History just reads it."""
    event_id = package.event.instance_id
    if package.rules.mission_table or announce:
        _, actor, _ = await service._lock(event_id)
    if package.rules.mission_table:
        row = await missions.state(service, event_id)
        active = await service.db.get(tables.Session, actor.active_session) if actor.active_session else None
        if active is None or active.event_id != event_id or active.started_at is None:
            missions.refresh(row, service.now, service.rng)
        # Before notice tracking, result responses already presented successor missions.
        pending = row.current.get("notice_pending", row.highest == 0 and row.current["plays"] == 0)
        if announce and pending:
            row.current = dict(row.current, notice_pending=False)
        return await assigned_mission(service.gateway.context, row.current, service.now), announce and pending
    progress = await service.db.get(tables.Progress, (event_id, service.user_id), populate_existing=True)
    index = min(progress.mission_index, len(package.rules.missions) - 1) if progress else 0
    rule = package.rules.missions[index]
    used = progress.mission_attempts if progress else 0
    deadline = (progress.mission_started if progress else service.now) + rule.time_limit
    present = False
    if announce and used == 0:
        generation = progress.mission_generation if progress else 0
        receipt_key = dict(
            user_id=service.user_id, event_id=event_id, action="mission_announcement", request_id=str(generation)
        )
        if await service.db.get(tables.Receipt, receipt_key) is None:
            service.db.add(tables.Receipt(**receipt_key, request_sha256=config.digest(receipt_key), response={}))
            present = True
    return (
        dict(
            level=index + 1,
            chance_count=rule.attempts,
            play_count=used,
            result=0,
            time_limit=rule.time_limit,
            limit_date=max(0, deadline - service.now) if rule.time_limit else 0,
            achievement_type=1,
            achievement_condition_id_list=[],
            is_special=False,
            achieved_count=0,
            achievement_count=rule.target,
            description=rule.description,
            first_clear_bonus=dict(reward_list=[], bonus_list=[]),
            clear_bonus=dict(reward_list=[], bonus_list=[]),
            mf_mission_id=rule.mission_id,
        ),
        present,
    )

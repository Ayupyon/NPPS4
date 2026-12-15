"""Native CF protocol, activated only by an explicitly scheduled definition."""

import pydantic
import sqlalchemy

from . import festival
from .. import idol
from .. import util
from ..system import live_model
from ..system.challenge_festival import catalog
from ..system.challenge_festival import config
from ..system.challenge_festival import engine
from ..system.challenge_festival import entry
from ..system.challenge_festival import gateway
from ..system.challenge_festival import native
from ..system.challenge_festival import tables
from ..system.challenge_festival import transport
from ..system.medley import config as rewards
from ..system.medley import native as shared_native


class Wire(pydantic.RootModel[dict]):
    pass


class CFContext(idol.SchoolIdolUserParams):
    async def __aenter__(self):
        await super().__aenter__()
        if catalog.events():
            try:
                if self.db.main.bind.dialect.name != "sqlite":
                    raise engine.CFError("CF storage currently requires SQLite")
                await self.db.main.execute(
                    sqlalchemy.update(tables.Actor)
                    .where(tables.Actor.user_id == -1)
                    .values(revision=tables.Actor.revision)
                )
            except BaseException:
                await self.db.cleanup()
                raise
        return self


def service(context: idol.SchoolIdolUserParams) -> engine.Engine:
    assert context.token is not None
    return engine.Engine(
        context.db.main, gateway.NPPSGateway(context), catalog.events(), context.token.user_id, util.time()
    )


async def require(context: CFContext, event_id: int) -> config.Event:
    try:
        event = catalog.require(event_id, util.time())
    except ValueError as exc:
        raise idol.error.IdolError(detail=str(exc), http_code=409) from exc
    if event not in await entry.visible(context):
        raise idol.error.IdolError(detail="CF client resources do not match this event", http_code=409)
    return event


async def mutate(context: CFContext, action: str, request: transport.Mutation) -> tuple[config.Event, dict]:
    event = await require(context, request.event_id)
    event_id, key, payload = transport.decode(action, request.model_dump())
    try:
        result = await service(context).execute(event_id, action, key, payload)
    except ValueError as exc:
        raise idol.error.IdolError(detail=str(exc), http_code=409) from exc
    return event, result


@idol.register("challenge", "challengeInfo")
async def info(context: CFContext) -> Wire:
    events = await entry.visible(context)
    if not events:
        return Wire({})
    actor = await context.db.main.get(tables.Actor, context.token.user_id)
    active = await context.db.main.get(tables.Session, actor.active_session) if actor and actor.active_session else None
    event = next(
        (e for e in events if active and e.event_id == active.event_id),
        min(events, key=lambda e: (e.phase(util.time()) != "active", e.start_at, e.event_id)),
    )
    return Wire(native.info(event, await service(context).status(event.event_id)))


@idol.register("challenge", "top", batchable=False)
async def top(context: CFContext, request: transport.Request) -> Wire:
    event = await require(context, request.event_id)
    s = service(context)
    claim = await s.execute(event.event_id, "claim", "native-results-home", {}) if s.now >= event.settle_until else {}
    current = await s.status(event.event_id)
    place = 0
    if current["pt"]:
        place = 1 + await s.db.scalar(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(tables.Progress)
            .where(
                tables.Progress.event_id == event.event_id,
                sqlalchemy.or_(
                    tables.Progress.pt > current["pt"],
                    sqlalchemy.and_(tables.Progress.pt == current["pt"], tables.Progress.user_id < s.user_id),
                ),
            )
        )
    return Wire(
        dict(
            event_status=dict(total_event_point=current["pt"], event_rank=place),
            event_reward_info=await shared_native.home_rewards(context, event),
            cf_ranking_rewards=claim.get("rewards", []),
            **native.info(event, current)
        )
    )


@idol.register("challenge", "init", batchable=False)
async def initialize(context: CFContext, request: transport.Init) -> Wire:
    event, view = await mutate(context, "init", request)
    return Wire(native.intermission(event, view))


@idol.register("challenge", "status", batchable=False)
async def status(context: CFContext, request: transport.Request) -> Wire:
    event = await require(context, request.event_id)
    view = await service(context).status(event.event_id)
    if view["session"] is None:
        raise idol.error.IdolError(detail="No active CF challenge", http_code=409)
    return Wire(native.intermission(event, view["session"]))


@idol.register("challenge", "proceed", batchable=False)
async def proceed(context: CFContext, request: transport.Proceed) -> Wire:
    _, view = await mutate(context, "proceed", request)
    current, song = view["current"], view["current"]["song"]
    live = live_model.LiveInfoWithNotes(
        live_difficulty_id=song["live_difficulty_id"],
        is_random=song["random_flag"],
        notes_list=current["chart_notes"][str(song["live_setting_id"])],
    )
    bonuses = [native.bonus(row["effect"], row["value"]) for row in current["arrangements"] + current["guests"]]
    limits, account = [0, *song["score_limits"]], current["charge"]["after_user_info"]
    return Wire(
        dict(
            **native.binding(view),
            live_list=[
                dict(
                    live_info=live.model_dump(mode="json"),
                    deck_info=dict(current["deck"]["native_deck_info"], prepared_hp_damage=0),
                    bonus_list=bonuses,
                )
            ],
            rank_info=[
                dict(rank=5 - i, rank_min=v, rank_max=limits[i + 1] - 1 if i < 4 else 0) for i, v in enumerate(limits)
            ],
            before_user_info=current["charge"]["before_user_info"],
            after_user_info=account,
            energy_full_time=account["energy_full_time"],
            over_max_energy=account["over_max_energy"],
            available_live_resume=True,
            can_activate_effect=True,
            no_skill=False,
            lp_factor=current["lp_factor"]
        )
    )


async def cleared(context: CFContext, event: config.Event, row: dict, course_id: int, round_number: int) -> dict:
    earned, song = row["live_clear"], row["song"]
    bonuses = []
    for source, records in (
        (510, row["arrangements"]),
        (520, row["guests"]),
        (550, [m for m in row["mission_result"] if m["achieved"]]),
    ):
        bonuses.extend(dict(native.bonus(r["effect"], r["value"]), bonus_from=source) for r in records)
    bonuses.extend(
        [
            dict(bonus_type=3030, bonus_param=event.score_percent[row["score_rank"]] / 100, bonus_from=530),
            dict(bonus_type=3030, bonus_param=event.combo_percent[row["combo_rank"]] / 100, bonus_from=540),
        ]
    )
    return dict(
        challenge_result=dict(
            live_info=[
                dict(
                    live_difficulty_id=song["live_difficulty_id"],
                    is_random=song["random_flag"],
                    ac_flag=0,
                    swing_flag=0,
                )
            ],
            rank=5 - row["score_rank"],
            combo_rank=5 - row["combo_rank"],
            total_love=earned["bond"],
            mission_result=[native.mission(m) for m in row["mission_result"]],
            bonus_list=bonuses,
            reward_info=native.round_rewards(event, row, course_id, round_number),
        ),
        before_user_info=earned["before_user_info"],
        after_user_info=earned["after_user_info"],
        next_level_info=[],
        effort_point=[],
        limited_effort_box={},
        is_effort_point_visible=False,
        **earned.get("daily", {}),
        **await festival.bond_page(context, row, earned)
    )


@idol.register("challenge", "checkpoint", batchable=False)
async def checkpoint(context: CFContext, request: transport.Checkpoint) -> Wire:
    event, view = await mutate(context, "checkpoint", request)
    return Wire(
        dict(
            **native.intermission(event, view),
            can_proceed=view["can_proceed"],
            **await cleared(context, event, view["checkpoint"], view["course_id"], request.cf_round)
        )
    )


@idol.register("challenge", "continue", batchable=False)
async def continue_live(context: CFContext, request: transport.Continue) -> Wire:
    _, view = await mutate(context, "continue", request)
    return Wire(dict(**native.binding(view), **view["continue_charge"]))


async def settlement(context: CFContext, action: str, request: transport.Bound) -> Wire:
    event, result = await mutate(context, action, request)
    earned = result["earned"]
    drop_items, reached = [], []
    for drop in result["drops"]:
        prize = rewards.Reward.model_validate(drop["reward"])
        preview = [] if "unit_rewards" in drop["delivery"] else await shared_native.preview_rewards(context, [prize])
        drop_items.extend(
            dict(row, rarity=native.RARITY[drop["grade"]]) for row in festival.delivered_rows(drop["delivery"], preview)
        )
    for prize in result["rewards"]:
        previews = await shared_native.preview_rewards(context, [rewards.Reward.model_validate(prize["prize"])])
        reached.extend(
            dict(row, required_event_point=prize["prize"]["threshold"])
            for row in festival.delivered_rows(prize["delivery"], previews)
        )
    upcoming = next(
        (r.threshold for r in sorted(event.rewards, key=lambda r: r.threshold) if r.threshold > result["after_pt"]),
        None,
    )
    next_reward = (
        dict(
            event_point=upcoming,
            rewards=await shared_native.preview_rewards(context, [r for r in event.rewards if r.threshold == upcoming]),
        )
        if upcoming
        else {}
    )
    before, after = result["before_pt"], result["after_pt"]
    data = dict(
        cf_terminal=True,
        cf_session_id=result["session_id"],
        before_user_info=earned["before_user_info"],
        after_user_info=earned["after_user_info"],
        next_level_info=earned["levels"],
        reward_item_list=drop_items,
        base_reward_info=dict(player_exp=earned["exp"], game_coin=earned["coin"], social_point=0),
        total_love=0,
        unit_list=[],
        used_buff_type_list=[],
        unlocked_subscenario_ids=[],
        effort_point=[],
        limited_effort_box={},
        is_effort_point_visible=False,
        event_info=dict(
            event_id=event.event_id,
            event_reward_info=reached,
            next_event_reward_info=next_reward,
            event_notice=[],
            event_point_info=dict(
                before_event_point=before,
                after_event_point=after,
                before_total_event_point=before,
                after_total_event_point=after,
                added_event_point=result["added_pt"],
                base_event_point=result["added_pt"],
            ),
        ),
    )
    if result["rounds"]:
        session = await context.db.main.get(tables.Session, result["session_id"])
        last = await cleared(context, event, result["rounds"][-1], session.course_id, len(result["rounds"]))
        data["challenge_result"] = last["challenge_result"]
    return Wire(data)


@idol.register("challenge", "gameover", batchable=False)
async def gameover(context: CFContext, request: transport.Gameover) -> Wire:
    return await settlement(context, "gameover", request)


@idol.register("challenge", "retire", batchable=False)
async def retire(context: CFContext, request: transport.Bound) -> Wire:
    return await settlement(context, "retire", request)


@idol.register("challenge", "finalize", batchable=False)
async def finalize(context: CFContext, request: transport.Bound) -> Wire:
    return await settlement(context, "finalize", request)

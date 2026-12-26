"""MF native protocol for isolated play. Enabled by selecting a package directory."""

import json
import uuid

import pydantic
import sqlalchemy

from .. import idol
from .. import util
from ..db import main
from . import live as live_game
from .mf_candidate import MFContext
from ..system import live
from ..system import unit
from ..system import user
from ..system.medley import catalog
from ..system.medley import engine
from ..system.medley import entry
from ..system.medley import gateway
from ..system.medley import native
from ..system.medley import missions as mission_rules
from ..system.medley import song_guest
from ..system.medley import tables


class Request(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    event_id: int = pydantic.Field(gt=0)


class Draw(Request):
    live_count: int = pydantic.Field(ge=1, le=3)
    mf_recovery_v1: bool = False


class MissionPage(Request):
    sort_type: int = 0
    page_id: int = pydantic.Field(default=0, ge=0, le=100000)


class Bound(Request):
    mf_session_id: str = pydantic.Field(min_length=32, max_length=32)


class Redraw(Bound):
    mf_operation_id: str = pydantic.Field(min_length=1, max_length=120)


class Deck(Bound):
    difficulty_ids: list[int] = pydantic.Field(min_length=1, max_length=3)
    lp_factor: int = pydantic.Field(ge=1, le=4)


class Start(Bound):
    unit_deck_id: int
    event_festival_item_ids: list[int]
    pause_assist: bool
    is_skill_on: bool


class NativeScore(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    max_combo: int = pydantic.Field(ge=0)
    score_smile: int = pydantic.Field(ge=0)
    score_cute: int = pydantic.Field(ge=0)
    score_cool: int = pydantic.Field(ge=0)
    perfect_cnt: int = pydantic.Field(ge=0)
    great_cnt: int = pydantic.Field(ge=0)
    good_cnt: int = pydantic.Field(ge=0)
    bad_cnt: int = pydantic.Field(ge=0)
    miss_cnt: int = pydantic.Field(ge=0)

    def result(self, hp: int | None) -> dict:
        values = {name: getattr(self, name + "_cnt") for name in ("perfect", "great", "good", "bad", "miss")}
        return dict(
            values, score=self.score_smile + self.score_cute + self.score_cool, max_combo=self.max_combo, remain_hp=hp
        )


class EncoreScore(NativeScore):
    difficulty: int | None = pydantic.Field(default=None, ge=1, le=6, exclude_if=lambda value: value is None)


class Clear(Bound):
    score_by_song: list[NativeScore] | None = pydantic.Field(default=None, min_length=1, max_length=3)
    encore_live_result: EncoreScore | None = None
    remain_hp: int | None = pydantic.Field(default=None, ge=0)


class Wire(pydantic.RootModel[dict]):
    pass


def service(c: idol.SchoolIdolUserParams) -> engine.Engine:
    return engine.Engine(c.db.main, gateway.NPPSGateway(c), catalog.packages(), c.token.user_id, util.time())


def package_for(event_id: int):
    return catalog.require(event_id, util.time())


async def run(s: engine.Engine, event_id: int, action: str, payload: dict, key: str | None = None) -> dict:
    try:
        return await s.execute(event_id, action, key or uuid.uuid4().hex, payload)
    except engine.MFError as exc:
        raise idol.error.IdolError(detail=str(exc), http_code=409) from exc


@idol.register("festival", "festivalInfo")
async def info(c: idol.SchoolIdolUserParams) -> Wire:
    visible = await entry.visible_packages(c)
    if not visible:
        return Wire({})
    p = min(visible, key=lambda v: (v.phase(util.time()) != "active", v.event.start_at, v.event.instance_id))
    top = await service(c).top(p.event.instance_id)
    return Wire(
        dict(
            base_info=dict(
                event_id=p.event.instance_id,
                asset_bgm_id=p.event.assets.bgm_id,
                event_point=top["event_point"],
                total_event_point=top["event_point"],
                whole_event_point=top["event_point"],
                # Native Trigger.Base clamps each member's roll to this percentage.
                max_skill_activation_rate=100,
            )
        )
    )


@idol.register("festival", "top")
async def top(c: MFContext, request: Request) -> Wire:
    p = package_for(request.event_id)
    s = service(c)
    gifts = []
    if p.event.native_test_revision and p.event.rank_rewards and p.phase(s.now) == "results":
        # The native home reopens after the event. Deliver into NPPS4's normal
        # present box using the same ledger as manual and retried claims.
        claim = await run(s, request.event_id, "claim", {}, "native-results-home")
        gifts = claim["gifts"]
    view = await s.top(request.event_id)
    if gifts:
        view["mf_ranking_gifts"] = gifts
    rank = 0
    progress = await s.db.get(tables.Progress, (request.event_id, s.user_id))
    if progress and progress.plays:
        rank = 1 + await s.db.scalar(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(tables.Progress)
            .where(
                tables.Progress.event_id == request.event_id,
                tables.Progress.plays > 0,
                tables.Progress.pt > progress.pt,
            )
        )
    view["event_status"] = dict(total_event_point=view["event_point"], event_rank=rank)
    view["event_reward_info"] = await native.home_rewards(c, p.event)
    view["mission_status"], view["is_new_mission"] = await native.mission_view(s, p, announce=True)
    if p.rules.mission_table:
        view["mission_index"] = view["mission_status"]["level"] - 1
    return Wire(view)


@idol.register("festival", "liveSetList", batchable=False)
async def draw(c: MFContext, request: Draw) -> Wire:
    p = package_for(request.event_id)
    s = service(c)
    # Reserve before checking an existing selection, including on duplicate calls.
    _, actor, _ = await s._lock(request.event_id)
    await s.release_expired(actor)
    if actor.active_session:
        session = await s.db.get(tables.Session, actor.active_session)
        if (
            request.mf_recovery_v1
            and session.user_id == s.user_id
            and session.event_id == request.event_id
            and session.state == "playing"
            and not session.main_results
        ):
            frozen = engine.config.Package.restore(session.snapshot["package"])
            view = s._public(session)
            selection = native.set_list(view, frozen.rules)
            selection["mf_recovery_v1"] = dict(
                event_id=session.event_id,
                user_id=session.user_id,
                deck_id=view["deck"]["deck_id"],
                festival=dict(event_festival_live_list=deck_rows(view)),
                live_data=await play_data(c, session, view, session.snapshot["is_skill_on"]),
            )
            return Wire(selection)
    if p.phase(s.now) != "active":
        raise idol.error.IdolError(detail="MF is not accepting new plays", http_code=409)
    if actor.active_session:
        if session.event_id != request.event_id or session.state != "selected":
            raise idol.error.IdolError(detail="finish or resume the current MF session", http_code=409)
        if len(session.snapshot["songs"]) == request.live_count:
            frozen = engine.config.Package.restore(session.snapshot["package"])
            return Wire(native.set_list(s._public(session), frozen.rules, p.rules))
        await run(s, request.event_id, "abort", dict(session_id=session.id))
    difficulty = min(map(int, p.rules.lp))
    view = await run(s, request.event_id, "select", dict(difficulties=[difficulty] * request.live_count, lp_factor=1))
    return Wire(native.set_list(view, p.rules))


@idol.register("festival", "updateLiveList", batchable=False)
async def redraw(c: MFContext, request: Redraw) -> Wire:
    p = package_for(request.event_id)
    s = service(c)
    view = await run(s, request.event_id, "reroll", dict(session_id=request.mf_session_id), request.mf_operation_id)
    session = await s.db.get(tables.Session, request.mf_session_id)
    frozen = engine.config.Package.restore(session.snapshot["package"])
    charge = view["redraw_charge"]
    return Wire(
        dict(
            native.set_list(view, frozen.rules, p.rules),
            before_user_info=charge["before_user_info"],
            after_user_info=charge["after_user_info"],
        )
    )


@idol.register("festival", "deckList", batchable=False)
async def decks(c: MFContext, request: Deck) -> Wire:
    package_for(request.event_id)
    s = service(c)
    view = await run(
        s,
        request.event_id,
        "configure",
        dict(session_id=request.mf_session_id, difficulties=request.difficulty_ids, lp_factor=request.lp_factor),
    )
    u = await c.db.main.get(main.User, s.user_id)
    session = await s.db.get(tables.Session, request.mf_session_id)
    frozen = engine.config.Package.restore(session.snapshot["package"])
    if not user.has_energy(u, engine.lp_cost(frozen.rules, view["songs"], view["lp_factor"]), t=s.now):
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_CURRENT_ENERGY)
    reserved = []
    if frozen.rules.mission_table:
        row = await mission_rules.state(s, request.event_id)
        if row.pending:
            reserved.append(mission_rules.bonus_wire(row.pending))
    return Wire(
        dict(
            festival=dict(event_festival_live_list=deck_rows(view)),
            festival_previous_item_ids=[],
            available_mission_bonus_list=reserved,
            energy_full_time=util.timestamp_to_datetime(u.energy_full_time),
            over_max_energy=u.over_max_energy,
            mf_session_id=request.mf_session_id,
        )
    )


def deck_rows(view: dict) -> list[dict]:
    return [
        dict(
            live_setting_id=t["live_setting_id"],
            live_difficulty_id=t["live_difficulty_id"],
            difficulty=t["difficulty"],
            is_random=False,
            swing_flag=0,
        )
        for t in view["songs"]
    ]


@idol.register("festival", "liveStart", batchable=False)
async def start(c: MFContext, request: Start) -> Wire:
    package_for(request.event_id)
    s = service(c)
    view = await run(
        s,
        request.event_id,
        "start",
        dict(
            session_id=request.mf_session_id,
            deck_id=request.unit_deck_id,
            arrangement_ids=request.event_festival_item_ids,
            pause_assist=request.pause_assist,
            is_skill_on=request.is_skill_on,
        ),
        request.mf_session_id,
    )
    session = await s.db.get(tables.Session, request.mf_session_id)
    return Wire(await play_data(c, session, view, request.is_skill_on))


async def play_data(c: MFContext, session: tables.Session, view: dict, skill: bool) -> dict:
    frozen = engine.config.Package.restore(session.snapshot["package"])
    if frozen.event.native_test_revision and view["encore_live_list"]:
        # Monitor.disappear indexes this array by difficulty slot, including MASTER at slot 5.
        charts = session.snapshot.get("native_encore_charts")
        if charts is None:
            track = session.snapshot["encore_song"]["track_id"]
            charts = sorted(
                (song.model_dump() for song in frozen.event.songs if song.track_id == track),
                key=lambda song: song["difficulty"],
            )
            if [song["difficulty"] for song in charts] != [1, 2, 3, 4, 6]:
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)
            for chart in charts:
                setting = await live.get_live_setting(c, chart["live_setting_id"])
                if setting is None:
                    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)
                chart["asset_background_id"] = setting.asset_background_id
            notes = session.snapshot["chart_notes"]
            missing = [song for song in charts if str(song["live_setting_id"]) not in notes]
            notes = {**notes, **await gateway.NPPSGateway(c).verify_songs(missing)}
            session.snapshot = {**session.snapshot, "native_encore_charts": charts, "chart_notes": notes}
        view = {**view, "encore_live_list": charts, "chart_notes": session.snapshot["chart_notes"]}
    output = native.live_start(view, skill)
    tiers = [
        t.rate
        for t in frozen.rules.encore_tiers
        if t.main_count == len(view["songs"]) and t.rate >= session.encore_roll
    ]
    # Native performs a synchronous threshold comparison. Send only the minimum
    # qualifying rate, committed after debit; never accept a client-selected roll.
    output["mf_encore_min_rate"] = min(tiers, default=101)
    return output


@idol.register("festival", "missionStatus", batchable=False)
async def missions(c: idol.SchoolIdolUserParams, request: MissionPage) -> Wire:
    s = service(c)
    package = package_for(request.event_id)
    page = max(1, request.page_id)
    column = tables.Session.response["mission"]
    records = (
        await s.db.scalars(
            sqlalchemy.select(column)
            .where(
                tables.Session.event_id == request.event_id,
                tables.Session.user_id == s.user_id,
                tables.Session.state.in_(["settled", "failed_settled", "expired"]),
            )
            .order_by(tables.Session.started_at.desc(), tables.Session.id.desc())
            .offset((page - 1) * 20)
            .limit(21)
        )
    ).all()
    rules = {m.mission_id: m for m in package.rules.missions}
    history = []
    for record in records[:20]:
        if not record:
            continue
        if "assigned" in record:
            status = await native.assigned_mission(c, record["assigned"], record["finished_at"])
            status.update(
                result={"success": 1, "continue": 0, "failed": 2}[record["outcome"]],
                play_count=record["play_count"],
                achieved_count=record["measured"],
            )
            history.append(status)
            continue
        rule = rules[record["mission_id"]]
        history.append(
            dict(
                level=record.get("level", 1),
                chance_count=rule.attempts,
                play_count=record.get("play_count", 0),
                result={"success": 1, "continue": 0, "failed": 2}[record["outcome"]],
                time_limit=rule.time_limit,
                limit_date=0,
                achievement_type=1,
                achievement_condition_id_list=[],
                is_special=False,
                achieved_count=record["measured"],
                achievement_count=rule.target,
                description=rule.description,
                first_clear_bonus=dict(reward_list=[], bonus_list=[]),
                clear_bonus=dict(reward_list=[], bonus_list=[]),
            )
        )
    return Wire(
        dict(
            now_mission=await native.mission(s, package),
            mission_status_list=history,
            next_page_id=page + 1 if len(records) > 20 else 0,
        )
    )


@idol.register("festival", "gameover", batchable=False)
async def gameover(c: MFContext, request: Clear) -> Wire:
    if request.encore_live_result is not None and request.score_by_song is not None:
        if request.remain_hp != 0:
            raise idol.error.IdolError(detail="failed encore must have zero remaining HP", http_code=409)
        return await reward(c, request)
    return await settle_native(c, request, abort=True)


@idol.register("festival", "liveReward", batchable=False)
async def reward(c: MFContext, request: Clear) -> Wire:
    return await settle_native(c, request, abort=False)


def delivered_rows(delivery: dict, preview: list[dict]) -> list[dict]:
    # Only actual delivery rows know the owning IDs and which copies overflowed.
    # Older settlements and non-unit prizes went directly to the gift box.
    if "unit_rewards" not in delivery:
        return [dict(row, reward_box_flag=True) for row in preview]
    return [
        dict(row, image_display_flag=1, item_option=json.dumps({"rank": row["rank"]} if "rank" in row else {}))
        for row in delivery["unit_rewards"]
    ]


def settlement_wire(receipt: dict) -> Wire:
    # The game decodes JSON null as truthy Lua userdata. Its reward views
    # distinguish ordinary boxes and inactive missions by an absent key.
    def omit_absent(value: object) -> object:
        if isinstance(value, dict):
            return {key: omit_absent(item) for key, item in value.items() if item is not None}
        if isinstance(value, list):
            return [omit_absent(item) for item in value]
        return value

    fields = {key: omit_absent(receipt[key]) for key in ("effort_point", "event_info") if key in receipt}
    # Older receipts advertised a zero-point tier with no item. The client treats
    # any event_point (including zero) as a real tier and reads its first reward.
    info = fields.get("event_info")
    if isinstance(info, dict) and info.get("next_event_reward_info") == {"event_point": 0, "rewards": []}:
        info["next_event_reward_info"] = {}
    return Wire({**receipt, **fields})


async def bond_page(c: MFContext, snapshot: dict, earned: dict) -> dict:
    # The page still renders all nine positions when nobody gained bond.
    units = []
    if "bond_before" in earned:
        deck = snapshot["deck"]
        cards = zip(deck["cards"], deck["native_deck_info"]["unit_list"], strict=True)
        for (card, live_card), before, after in zip(cards, earned["bond_before"], earned["bond_after"], strict=True):
            info = await unit.get_unit_info(c, card["unit_id"])
            rarity = await unit.get_unit_rarity(c, info.rarity)
            maximum = rarity.after_love_max if live_card["is_rank_max"] else rarity.before_love_max
            row = live_game.LiveRewardResponseUnitList(
                unit_id=card["unit_id"],
                unit_owning_user_id=card["id"],
                position=live_card["position"],
                level=live_card["level"],
                level_limit_id=unit.resolve_unit_level_limit_id(
                    card["unit_id"], card["level_limit_id"], info.rarity, context=c
                ),
                display_rank=live_card["display_rank"],
                unit_skill_level=live_card["unit_skill_level"],
                is_rank_max=live_card["is_rank_max"],
                is_level_max=live_card["is_level_max"],
                before_love=before,
                love=after,
                max_love=maximum,
                is_love_max=after >= rarity.after_love_max,
                is_signed=card.get("is_signed", False),
            )
            units.append(row.model_dump())
    return dict(
        unit_list=units, used_buff_type_list=[], unlocked_subscenario_ids=[], unlocked_multi_unit_scenario_ids=[]
    )


async def settle_native(c: MFContext, request: Clear, *, abort: bool) -> Wire:
    # Requires separately checkpointed main/encore records; totals cannot fabricate them.
    s = service(c)
    receipt_action = "native_abort" if abort else "native_reward"
    cache_key = (s.user_id, request.event_id, receipt_action, request.mf_session_id)
    saved = await s.db.get(tables.Receipt, cache_key)
    digest = engine.config.digest(request.model_dump())
    if saved:
        if saved.request_sha256 != digest:
            raise idol.error.IdolError(detail="conflicting MF settlement retry", http_code=409)
        response = saved.response
        if "unit_list" not in response and response["state"] == "settled":
            session = await s.db.get(tables.Session, request.mf_session_id)
            response = {**response, **await bond_page(c, session.snapshot, response["live_rewards"])}
        return settlement_wire(response)
    bound = dict(session_id=request.mf_session_id)
    session = await s.db.get(tables.Session, request.mf_session_id)
    if not session or (session.user_id, session.event_id) != (s.user_id, request.event_id):
        raise idol.error.IdolError(detail="unknown MF session", http_code=409)
    frozen = engine.config.Package.restore(session.snapshot["package"])
    if not abort and request.score_by_song is not None and s.now < frozen.event.settle_until:
        view = s._public(session)
        if len(view["songs"]) != len(request.score_by_song):
            raise idol.error.IdolError(detail="incomplete per-track results", http_code=409)
        for i, row in enumerate(request.score_by_song):
            hp = request.remain_hp if i + 1 == len(view["songs"]) and request.encore_live_result is None else None
            recorded = row.result(hp)
            if i < len(view["main_results"]):
                prior = view["main_results"][i]
                if hp is None:
                    recorded["remain_hp"] = prior["remain_hp"]
            view = await run(
                s, request.event_id, "song", dict(bound, index=i, result=recorded), request.mf_session_id + f":main:{i}"
            )
        extra = request.encore_live_result
        if extra:
            if view["encore_state"] == "offered":
                await run(
                    s, request.event_id, "encore", dict(bound, decision="accept"), request.mf_session_id + ":accept"
                )
            await run(
                s,
                request.event_id,
                "encore",
                dict(
                    bound,
                    decision="fail" if request.remain_hp == 0 else "clear",
                    result=extra.result(request.remain_hp),
                    **({"difficulty": extra.difficulty} if extra.difficulty is not None else {}),
                ),
                request.mf_session_id + ":encore",
            )
        elif view["encore_state"] == "offered":
            await run(
                s, request.event_id, "encore", dict(bound, decision="decline"), request.mf_session_id + ":decline"
            )
    mission_status = None if frozen.rules.mission_table else await native.mission(s, frozen)
    result = await run(s, request.event_id, "abort" if abort else "finish", bound, request.mf_session_id)
    mission = result.get("mission")
    if mission is None and not abort:
        raise idol.error.IdolError(detail="MF session was cancelled before play", http_code=409)
    new_mission = None
    if mission:
        if "assigned" in mission:
            mission_status = await native.assigned_mission(c, mission["assigned"], mission["finished_at"])
        mission_status.update(
            result={"success": 1, "continue": 0, "failed": 2}[mission["outcome"]],
            level=mission["level"],
            play_count=mission["play_count"],
            achieved_count=mission["measured"],
        )
        if mission["outcome"] != "continue":
            new_mission, _ = await native.mission_view(s, frozen, announce=True)
    else:
        mission_status = None
        progress = await s.db.get(tables.Progress, (request.event_id, s.user_id))
        points = progress.pt if progress else 0
        result = dict(result, before_pt=points, after_pt=points, live_rewards={}, pt_breakdown={})
    earned = result["live_rewards"]
    if not earned.get("before_user_info"):
        account = await s.db.get(main.User, s.user_id)
        current_info = (await user.get_user_info(c, account)).model_dump(mode="json")
        earned = dict(earned, before_user_info=current_info, after_user_info=current_info)
    pt = result["pt_breakdown"]
    p = frozen

    per_song_support = "song_guests" in session.snapshot
    drop_groups = {"live_clear": [], "guest_bonus": []} if per_song_support else []
    if result["state"] == "settled":
        for drop in session.snapshot["drops"]:
            prize = engine.config.Reward.model_validate(drop["reward"])
            preview = [] if "unit_rewards" in drop else await native.preview_rewards(c, [prize])
            group = delivered_rows(drop, preview)
            if per_song_support:
                # The native reward form enumerates named sources and uses rarity
                # for the box surface before revealing the underlying item.
                source = "guest_bonus" if "guest_song" in drop else drop.get("source", "live_clear")
                rarity = song_guest.BOXES[drop["grade"]][1]
                drop_groups.setdefault(source, []).extend(dict(item, rarity=rarity) for item in group)
            else:
                drop_groups.append(group)
    before, after = result["before_pt"], result["after_pt"]
    reached, upcoming = [], []
    if p:
        for threshold in sorted({r.threshold for r in p.event.rewards}):
            if threshold <= before:
                continue
            prizes = [r for r in p.event.rewards if r.threshold == threshold]
            if threshold > after:
                upcoming.append(dict(event_point=threshold, rewards=await native.preview_rewards(c, prizes)))
                break
            for prize in prizes:
                delivery = {}
                if prize.kind == "unit":
                    key = (request.event_id, s.user_id, "pt:" + prize.key)
                    award = await s.db.get(tables.Ledger, key)
                    if award and award.session_id == session.id:
                        delivery = award.delivery
                preview = [] if "unit_rewards" in delivery else await native.preview_rewards(c, [prize])
                reached.extend(dict(row, required_event_point=threshold) for row in delivered_rows(delivery, preview))
    wire = settlement_wire(
        dict(
            result,
            **earned.get("daily", {}),
            rank=pt.get("score_rank", 5),
            combo_rank=pt.get("combo_rank", 5),
            before_user_info=earned.get("before_user_info"),
            after_user_info=earned.get("after_user_info"),
            total_love=earned.get("bond", 0),
            **await bond_page(c, session.snapshot, earned),
            next_level_info=earned.get("levels", []),
            effort_point=earned.get("effort_point", []),
            limited_effort_box=earned.get("limited_effort_box", {}),
            is_effort_point_visible=bool(earned.get("effort_point")),
            reward_item_list=drop_groups,
            base_reward_info=dict(player_exp=earned.get("exp", 0), game_coin=earned.get("coin", 0), social_point=0),
            event_info=dict(
                event_id=request.event_id,
                event_point_info=dict(
                    before_event_point=before,
                    after_event_point=after,
                    before_total_event_point=before,
                    after_total_event_point=after,
                    added_event_point=result["added_pt"],
                    base_event_point=pt.get("base", 0) * pt.get("lp_factor", 1),
                    score_rank_rate=pt.get("score_percent", 100) / 100,
                    combo_rank_rate=pt.get("combo_percent", 100) / 100,
                    item_bonus=pt.get("arrangement_percent", 100) / 100,
                    guest_bonus=pt.get("guest_percent", 100) / 100,
                    event_yell_rate=pt.get("yell_percent", 100) / 100,
                ),
                mission_status=mission_status,
                new_mission_status=new_mission,
                event_reward_info=reached,
                next_event_reward_info=upcoming[0] if upcoming else {},
                event_mission_reward_info=(
                    delivered_rows(mission["gift"], mission_status["first_clear_bonus"]["reward_list"])
                    if mission and mission.get("gift")
                    else []
                ),
                event_mission_bonus_reward_info=(
                    mission_status["clear_bonus"]["bonus_list"]
                    if mission and "assigned" in mission and mission["outcome"] == "success"
                    else []
                ),
                event_notice=[],
            ),
        )
    )
    s.db.add(
        tables.Receipt(
            user_id=s.user_id,
            event_id=request.event_id,
            action=receipt_action,
            request_id=request.mf_session_id,
            request_sha256=engine.config.digest(request.model_dump()),
            response=wire.root,
        )
    )
    await s.db.flush()
    return wire

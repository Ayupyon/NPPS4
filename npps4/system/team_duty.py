"""Native cooperative-event adapters for the 0.5.0 test event."""

import contextlib
import contextvars
import functools
import hashlib
import json
import math

import pydantic
import sqlalchemy

from . import score_match as sm
from . import team_duty_bots as bots
from . import team_duty_protocol as protocol
from . import team_duty_rewards as rewards
from . import team_duty_rooms as rooms
from . import team_duty_rules as rules
from .events import schedule
from .. import idol
from .. import util
from ..db import main
from ..db import team_duty as db

from typing import Any

_instance = contextvars.ContextVar[schedule.Event | None]("team_duty_instance", default=None)


@contextlib.contextmanager
def using(instance: schedule.Event):
    token = _instance.set(instance)
    try:
        yield
    finally:
        _instance.reset(token)


def selected(event_id: int | None = None) -> schedule.Event | None:
    scheduler = schedule.current()
    if event_id is not None:
        return scheduler.get(event_id, schedule.EventType.TEAM_DUTY)
    instances = scheduler.instances(schedule.EventType.TEAM_DUTY)
    return next(
        (event for event in instances if event.phase(util.time()) != schedule.EventPhase.HIDDEN),
        next(iter(instances), None),
    )


def current() -> schedule.Event | None:
    return _instance.get() or selected()


def configuration() -> dict:
    instance = current()
    return instance.options if instance else {}


def policy() -> rules.Rules:
    instance = current()
    if instance is None:
        raise idol.error.IdolError(detail="活动暂未开放", http_code=403)
    return instance.rules


def assets() -> dict:
    return configuration().get("assets_data", {})


class Wire(pydantic.RootModel[dict]):
    pass


class Request(pydantic.RootModel[dict]):
    pass


def enabled() -> bool:
    instance = current()
    return instance is not None and instance.phase(util.time()) != schedule.EventPhase.HIDDEN


def client_requests(c: Any) -> list[dict]:
    raw = c.raw_request_data
    if isinstance(raw, (bytes, str)):
        try:
            raw = json.loads(raw)
        except (ValueError, UnicodeError):
            return []
    rows = raw if isinstance(raw, list) else [raw]
    return rows if rows and all(isinstance(row, dict) for row in rows) else []


def capable(c: Any) -> bool:
    requests = client_requests(c)
    minimum = configuration().get("minimum_song_asset_revision", 0)
    return bool(requests) and all(
        type(row.get("team_duty_protocol")) is int
        and row["team_duty_protocol"] == 1
        and (not minimum or type(row.get("team_duty_assets")) is int and row["team_duty_assets"] >= minimum)
        for row in requests
    )


async def session_capable(c: Any, *, remember: bool = False) -> bool:
    """Native post-result calls may omit the Lua overlay's compatibility marker.

    Only inherit an earlier handshake from this authenticated session, never
    from another login or an explicit incompatible protocol. Caller locks writes.
    """
    from . import team_duty_content

    if not await team_duty_content.ready(c):
        return False
    requests = client_requests(c)
    direct = capable(c)
    if not direct and (
        not requests or any("team_duty_protocol" in row or "team_duty_assets" in row for row in requests)
    ):
        return False
    token = getattr(c, "token_text", None)
    if not token or not getattr(c, "token", None):
        return direct
    kind = "client_capability"
    session_hash = hashlib.sha256(token.encode()).hexdigest()
    cached = await get_payload(c, 0, c.token.user_id, kind)
    if direct:
        revision = min(row["team_duty_assets"] if type(row.get("team_duty_assets")) is int else 0 for row in requests)
        value = dict(session_hash=session_hash, protocol=1, assets=revision)
        if remember and cached != value:
            await put_payload(c, 0, c.token.user_id, kind, value)
        return True
    if (
        cached
        and cached.get("session_hash") == session_hash
        and cached.get("protocol") == 1
        and cached.get("assets", 0) >= configuration().get("minimum_song_asset_revision", 0)
    ):
        c.team_duty_asset_revision = cached.get("assets", 0)
        return True
    return False


def make_rooms(c: Any) -> rooms.Rooms:
    return rooms.Rooms(
        c,
        policy(),
        public_wait=configuration().get("public_wait_seconds"),
        bot_factory=functools.partial(bots.sample, c, assets()) if configuration().get("dynamic_bots") else None,
        cheer_factory=functools.partial(cheer_snapshot, c),
    )


def cheer_units() -> list[dict]:
    """Operational roster; never changes an existing room's scoring-policy digest."""
    rows = configuration().get("cheer_units", [])
    seen = set()
    for row in rows:
        if (
            type(row.get("unit_id")) is not int
            or row["unit_id"] <= 0
            or row["unit_id"] in seen
            or any(type(row.get(k)) is not int or not 0 <= row[k] <= 100 for k in ("amount", "rank_max_amount"))
        ):
            raise ValueError("invalid team-duty cheer roster")
        seen.add(row["unit_id"])
    return [
        dict(unit_id=r["unit_id"], amount=r["amount"], rank_max_amount=r["rank_max_amount"], cheer_type=1) for r in rows
    ]


def cheer_kind() -> str:
    return "cheer:" + hashlib.sha256(policy().instance.encode()).hexdigest()[:24]


async def cheer_snapshot(c: Any, uid: int) -> dict:
    selected = await get_payload(c, 0, uid, cheer_kind()) or {}
    roster = {r["unit_id"]: r for r in cheer_units()}
    slots = []
    for slot in selected.get("slots", []):
        card = await c.db.main.get(main.Unit, slot["unit_owning_user_id"])
        if card is None or card.user_id != uid or not card.active or card.unit_id not in roster:
            continue
        master = await sm.unit.get_unit_info(c, card.unit_id)
        rule = roster[card.unit_id]
        amount = rule["rank_max_amount"] if card.rank >= master.rank_max else rule["amount"]
        slots.append(dict(position=slot["position"], unit_owning_user_id=card.id, unit_id=card.unit_id, amount=amount))
    return dict(percent=100 + sum(s["amount"] for s in slots), slots=slots)


async def save_cheer(c: Any, request: Any) -> None:
    try:
        await sm.friend.lock(c)
        if not enabled() or request.event_id != policy().event_id or not policy().start <= util.time() < policy().end:
            raise rooms.DutyError("应援队伍编辑已关闭")
        if not await session_capable(c, remember=True):
            raise rooms.DutyError("请先进入友情大合战活动页面")
        await make_rooms(c)._lock()
        slots = request.unit_deck_detail
        if len({s.position for s in slots}) != len(slots) or len({s.unit_owning_user_id for s in slots}) != len(slots):
            raise rooms.DutyError("应援位置或社员实例重复")
        allowed = {r["unit_id"] for r in cheer_units()}
        for slot in slots:
            card = await c.db.main.get(main.Unit, slot.unit_owning_user_id)
            if card is None or card.user_id != c.token.user_id or not card.active or card.unit_id not in allowed:
                raise rooms.DutyError("应援社员不属于当前账号或不符合本活动条件")
        await put_payload(c, 0, c.token.user_id, cheer_kind(), dict(slots=[s.model_dump() for s in slots]))
    except rooms.DutyError as exc:
        raise idol.error.IdolError(detail=str(exc), http_code=403) from exc


def presentation_bgm(c: Any) -> int:
    """Only select the original music when the client carries its audio files."""
    requests = client_requests(c)
    revision = configuration()["presentation"]["minimum_asset_revision"]
    if getattr(c, "team_duty_asset_revision", 0) >= revision:
        return configuration()["presentation"]["asset_bgm_id"]
    if requests and all(
        isinstance(row, dict) and type(row.get("team_duty_assets")) is int and row["team_duty_assets"] >= revision
        for row in requests
    ):
        return configuration()["presentation"]["asset_bgm_id"]
    return configuration()["presentation"]["legacy_asset_bgm_id"]


def descriptor() -> dict:
    return dict(
        event_id=policy().event_id,
        event_category_id=6,
        event_category=6,
        name=configuration()["name"],
        open_date=util.timestamp_to_datetime(current().window.open_at),
        start_date=util.timestamp_to_datetime(policy().start),
        end_date=util.timestamp_to_datetime(policy().end),
        close_date=util.timestamp_to_datetime(current().window.close_at),
        banner_asset_name=configuration()["banner_asset"],
        result_banner_asset_name=configuration()["banner_asset"],
        description=configuration().get("description", "四人协作达成任务，积累活动PT和共同目标分数，领取活动奖励。"),
        member_category=configuration().get("member_category", 1),
        team_duty_protocol=1,
    )


async def get_payload(c: Any, rid: int, uid: int, kind: str) -> dict | None:
    value = (
        await c.db.main.execute(
            sqlalchemy.select(db.payload.c.data).where(
                db.payload.c.room_id == rid, db.payload.c.user_id == uid, db.payload.c.kind == kind
            )
        )
    ).scalar_one_or_none()
    return json.loads(value) if value else None


async def put_payload(c: Any, rid: int, uid: int, kind: str, value: dict) -> None:
    old = await get_payload(c, rid, uid, kind)
    if old is None:
        await c.db.main.execute(db.payload.insert().values(room_id=rid, user_id=uid, kind=kind, data=rules.dump(value)))
    else:
        await c.db.main.execute(
            db.payload.update()
            .where(db.payload.c.room_id == rid, db.payload.c.user_id == uid, db.payload.c.kind == kind)
            .values(data=rules.dump(value))
        )


async def progress(c: Any, uid: int) -> dict:
    row = (
        (
            await c.db.main.execute(
                sqlalchemy.select(db.progress).where(
                    db.progress.c.instance == policy().instance, db.progress.c.user_id == uid
                )
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row else dict(points=0, played=0, best_score=0)


async def prepare_deck(c: Any, uid: int, deck_id: int) -> tuple[rules.PreparedDeck, dict]:
    u = await sm.user.get(c, uid)
    deck = await sm.unit.load_unit_deck(c, u, deck_id)
    if not deck or len(deck[1]) != 9 or len(set(deck[1])) != 9 or 0 in deck[1]:
        raise rooms.DutyError("请先编成九名社员的完整队伍")
    cards = [await sm.unit.get_unit(c, x) for x in deck[1]]
    if any(x is None or x.user_id != uid or not x.active for x in cards):
        raise rooms.DutyError("队伍中的社员不可用，请重新编队")
    full = [(await sm.unit.get_unit_data_full_info(c, x))[0] for x in cards]
    masters = [await sm.unit.get_unit_info(c, x.unit_id) for x in cards]
    # User-supplied aid-P table: UR=40, SSR=24, SR=11, R=5 per skill level.
    power = sum(
        {1: 0, 2: 5, 3: 11, 4: 40, 5: 24}.get(int(m.rarity), 0) * f.unit_skill_level for m, f in zip(masters, full)
    )
    microphones = 1 + sum(power >= threshold for threshold in (90, 180, 270, 450, 630, 930, 1380, 2010, 2880))
    stats = await sm.NoGuestCalculator(c).get_live_stats(
        deck_id, cards, None, (await sm.museum.get_museum_info_data(c, u)).parameter
    )
    frozen = dict(
        deck_id=deck_id,
        owning_ids=deck[1],
        cards=[f.model_dump(mode="json") for f in full],
        stats=stats.model_dump(mode="json"),
        microphones=microphones,
    )
    digest = hashlib.sha256(rules.dump(frozen).encode()).hexdigest()
    return rules.PreparedDeck(deck_id=deck_id, microphones=microphones, snapshot_hash=digest), frozen


async def deck_list(c: Any, uid: int) -> list[rules.PreparedDeck]:
    numbers = (
        (await c.db.main.execute(sqlalchemy.select(main.UnitDeck.deck_number).where(main.UnitDeck.user_id == uid)))
        .scalars()
        .all()
    )
    out = []
    for number in numbers:
        try:
            item, _ = await prepare_deck(c, uid, number)
            out.append(item)
        except rooms.DutyError:
            pass
    if not out:
        raise rooms.DutyError("请先编成至少一支完整的九人队伍")
    return out


async def common_mission(c: Any, uid: int, *, acknowledge: bool = False) -> dict:
    if configuration().get("rewards_enabled"):
        return await rewards.common_mission(c, policy(), uid, acknowledge=acknowledge)
    total = 0
    rows = (
        await c.db.main.execute(
            sqlalchemy.select(db.room.c.result).where(
                db.room.c.instance == policy().instance, db.room.c.state == "settled"
            )
        )
    ).scalars()
    for raw in rows:
        for p in json.loads(raw)["players"]:
            if p["user_id"] is not None and p["paid"] and not p["result"]["failed"]:
                total += p["result"]["score"]
    own = await progress(c, uid)
    goal = 10000000
    mission = dict(
        all_user_mission_id=1,
        all_user_mission_type=1,
        goal_value=goal,
        mission_value=total,
        current_value=total,
        accomplished_value=total,
        title_num=1,
        has_played=own["played"] > 0,
        start_date=util.timestamp_to_datetime(policy().start),
        end_date=util.timestamp_to_datetime(policy().end),
        goal_list=[
            dict(
                goal_value=goal,
                achieved=total >= goal,
                now_achieved=False,
                reward=dict(add_type=3000, item_id=1, amount=0, test_only=True),
                reward_list=[],
                reward_item_list=[],
            )
        ],
        reward_list=[],
        achieved=total >= goal,
        now_achieved=False,
    )
    return dict(all_user_mission_total=total, all_user_mission=mission, all_user_mission_list=[mission])


async def players(c: Any, engine: rooms.Rooms, view: dict) -> list[dict]:
    out = []
    members = await engine._seats(view["room_id"])
    result_by_position = {p["position"]: p for p in (view["result"] or {}).get("players", [])}
    point_ranks = (
        {row["user_id"]: row["rank"] for row in await rewards.rank_rows(c, policy(), "point")}
        if configuration().get("rewards_enabled")
        else {}
    )
    for seat in members:
        uid = seat["user_id"]
        deck = json.loads(seat["deck"]) if seat["deck"] else {}
        if uid is None:
            row = deck.get("bot_profile") or sm.npc_profile(seat["position"], 0)
            row.setdefault("setting_award_id", 1)
        else:
            row = await get_payload(c, view["room_id"], uid, "profile")
            if row is None:
                row = await sm.profile(c, await sm.user.get(c, uid))
            if "setting_award_id" not in row:
                # Legacy room profiles omitted the title required by history_detail.
                row["setting_award_id"] = (await sm.user.get(c, uid)).active_award
            p = await progress(c, uid)
            row["event_status"] = dict(
                event_point=p["points"], total_event_point=p["points"], event_rank=point_ranks.get(uid, 0)
            )
        microphones = deck.get("microphones", 1)
        row.update(
            position=seat["position"],
            chat_id="0-0",
            # TeamRoomPlayerForm reads these fields from an object, not a status enum.
            room_user_status=dict(has_selected_deck=seat["deck"] is not None, event_team_duty_base_point=microphones),
            event_team_duty_base_point=microphones,
        )
        if seat["position"] in result_by_position:
            result = result_by_position[seat["position"]]
            r = result["result"]
            row["result"] = dict(
                status=6 if r["failed"] else 5,
                score=r["score"],
                max_combo=r["max_combo"],
                rank=result["rank"],
                mission_value=r[view["mission"]],
                all_user_mission_value=r["score"] if not r["failed"] and uid else 0,
                is_full_combo=not r["failed"] and r["max_combo"] == view["song"]["notes"],
                time_up=False,
                is_suspended=r["failed"],
                perfect_cnt=r["perfect"],
                score_smile=r["score"],
                score_cute=0,
                score_cool=0,
            )
        out.append(row)
    return out


async def wait_wire(c: Any, engine: rooms.Rooms, view: dict) -> dict:
    current = util.time()
    return dict(
        room_id=view["room_id"],
        matching_user=await players(c, engine, view),
        capacity=4,
        start_flag=view["state"] in ("ready", "playing", "settled") and current >= (view["ready_at"] or 0),
        end_flag=view["state"] == "settled",
        start_wait_time=max(0, (view["ready_at"] or view["deadline"]) - current),
        end_wait_time=max(0, view["deadline"] - current),
        polling_interval=1,
        player_num=len(view["players"]),
        room_player_num=len(view["players"]),
        is_make_match=view["state"] != "private_lobby",
        make_match_flag=view["state"] != "private_lobby",
        is_closed=view["state"] == "cancelled",
        closed_flag=view["state"] == "cancelled",
    )


def base_lp(difficulty: int) -> int:
    if configuration().get("free_play"):
        return 0
    cost = configuration()["lp_costs"][str(difficulty)]
    if type(cost) is not int or not 1 <= cost <= 100:
        raise ValueError("invalid cooperative LP cost")
    return cost


async def check_play_available(c: Any, uid: int, cost: int = 0) -> None:
    u = await sm.user.get(c, uid)
    if await sm.live.get_live_in_progress(c, u):
        raise rooms.DutyError("请先完成其他演唱会")
    other = (
        await c.db.main.execute(sqlalchemy.text("SELECT room_id FROM sif006_active WHERE user_id=:u"), dict(u=uid))
    ).scalar()
    if other:
        raise rooms.DutyError("请先结束正在进行的积分赛")
    if not sm.user.has_energy(u, cost):
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_CURRENT_ENERGY)


async def energy_status(c: Any, uid: int) -> dict:
    u = await sm.user.get(c, uid)
    return dict(energy_full_time=util.timestamp_to_datetime(u.energy_full_time), over_max_energy=u.over_max_energy)


async def charge_entry(c: Any, rid: int, uid: int) -> None:
    """Debit once at public entry/private selection, in the room transaction."""
    # Missing plans belong to rooms entered before LP charging was enabled.
    plan = await get_payload(c, rid, uid, "billing")
    if plan is None or await get_payload(c, rid, uid, "lp_charge") is not None:
        return
    cost = plan["cost"]
    await check_play_available(c, uid, cost)
    u = await sm.user.get(c, uid)
    now = util.time()
    before = sm.user.get_current_energy(u, now)
    if cost:
        sm.user.sub_energy(u, cost, t=now)
    await put_payload(
        c,
        rid,
        uid,
        "lp_charge",
        dict(cost=cost, before=before, after=sm.user.get_current_energy(u, now), charged_at=now),
    )


async def entry_is_free(c: Any, rid: int, uid: int) -> bool:
    plan = await get_payload(c, rid, uid, "billing")
    return plan is None or plan["cost"] == 0


async def require_entry_charge(c: Any, rid: int, uid: int) -> None:
    if not await entry_is_free(c, rid, uid) and await get_payload(c, rid, uid, "lp_charge") is None:
        raise rooms.DutyError("请先完成入场确认")


async def live_start(c: Any, engine: rooms.Rooms, rid: int, uid: int) -> dict:
    old = await get_payload(c, rid, uid, "play")
    if old:
        return old
    room = await engine._room(rid)
    seat = await engine._member(rid, uid)
    frozen = await get_payload(c, rid, uid, "deck")
    if not frozen:
        raise rooms.DutyError("队伍尚未准备好")
    checked, new_deck = await prepare_deck(c, uid, frozen["deck_id"])
    if rules.dump(new_deck) != rules.dump(frozen):
        raise rooms.DutyError("入房后队伍发生变化，请重新进入")

    async def guard_start(context: Any, user_id: int, unused_cost: int) -> None:
        # The native flow spends LP before deck selection, never a second time here.
        await require_entry_charge(context, rid, user_id)
        await check_play_available(context, user_id)

    view = await engine.start(rid, uid, util.time(), guard_start)
    asset = assets()[str(view["song"]["live_difficulty_id"])]
    song = asset["song"]
    limits = [0] + [song[k + "_rank_score"] for k in ("c", "b", "a", "s")]
    u = await sm.user.get(c, uid)
    response = dict(
        rank_info=[
            dict(rank=5 - i, rank_min=v, rank_max=limits[i + 1] - 1 if i < 4 else 0) for i, v in enumerate(limits)
        ],
        energy_full_time=util.timestamp_to_datetime(u.energy_full_time),
        over_max_energy=u.over_max_energy,
        available_live_resume=False,
        live_list=[dict(live_info=asset["chart"], deck_info=frozen["stats"])],
        live_clear_cnt=0,
        is_marathon_event=False,
        no_skill=False,
        can_activate_effect=True,
        event_team_duty=protocol.support_response(view),
        test_free_play=await entry_is_free(c, rid, uid),
    )
    await put_payload(c, rid, uid, "play", response)
    return response


async def reward_wire(c: Any, engine: rooms.Rooms, rid: int, uid: int, view: dict) -> dict:
    existing = await get_payload(c, rid, uid, "reward")
    if existing:
        wire = protocol.result_response(existing)
        # Repair old zero-rank display snapshots without settling or granting again.
        missing = {
            i: row["user_info"]["user_id"]
            for i, row in enumerate(wire["matching_user"])
            if row.get("user_info", {}).get("user_id")
            and row.get("event_status", {}).get("total_event_point", 0) > 0
            and row["event_status"].get("event_rank", 0) == 0
        }
        if missing and configuration().get("rewards_enabled"):
            ranks = {row["user_id"]: row["rank"] for row in await rewards.rank_rows(c, policy(), "point")}
            wire["matching_user"] = list(wire["matching_user"])
            for index, user_id in missing.items():
                row = wire["matching_user"][index]
                wire["matching_user"][index] = row | {
                    "event_status": row["event_status"] | {"event_rank": ranks.get(user_id, 0)}
                }
        return wire
    from ..game import live as live_models

    frozen = await get_payload(c, rid, uid, "deck")
    if not frozen:
        raise rooms.DutyError("缺少结算队伍")
    receipt = view["receipt"]
    if not receipt:
        raise rooms.DutyError("房间仍在等待其他玩家")
    result = receipt["result"]
    song = assets()[str(view["song"]["live_difficulty_id"])]["song"]
    u = await sm.user.get(c, uid)
    info = (await sm.user.get_user_info(c, u)).model_dump(mode="json")
    full = [(await sm.unit.get_unit_data_full_info(c, await sm.unit.get_unit(c, x)))[0] for x in frozen["owning_ids"]]
    own = await progress(c, uid)
    total = own["points"]
    gain = receipt["points"]
    factor = (await engine._member(rid, uid))["factor"]
    mission_rate = rules.mission_rank(view["result"]["total"], view["result"]["target"])[2] / 100
    breakdown = receipt.get("point_breakdown")
    point_info = dict(
        before_event_point=total - gain,
        after_event_point=total,
        before_total_event_point=total - gain,
        after_total_event_point=total,
        gained_event_point=gain,
        gain_event_point=gain,
        event_point=gain,
        event_point_rate=100,
        event_point_bonus=0,
        event_yell_percent=breakdown.get("cheer", 100) if breakdown else 100,
        base_event_point=(
            breakdown["base"] if breakdown else (view["song"]["base_points"] * factor if not result["failed"] else 0)
        ),
        clear_event_point=gain,
        added_event_point=gain,
        score_rank_rate=breakdown["score"] / 100 if breakdown else 1,
        combo_rank_rate=breakdown["combo"] / 100 if breakdown else 1,
        team_rank_rate=breakdown["team"] / 100 if breakdown else policy().contribution_rates[receipt["rank"] - 1] / 100,
        mission_rank_rate=breakdown["mission"] / 100 if breakdown else mission_rate,
        event_yell_rate=breakdown.get("cheer", 100) / 100 if breakdown else 1,
    )
    mission = protocol.matching_response(view, [])["event_team_duty"]
    mission.update(
        mission_rank=view["result"]["mission_rank"],
        mission_value=view["result"]["total"],
        all_user_mission_value=result["score"] if not result["failed"] else 0,
        reward_list=[],
    )
    wire = dict(
        before_user_info=info,
        after_user_info=info,
        rank=5 - sum(result["score"] >= song[k + "_rank_score"] for k in ("c", "b", "a", "s")),
        combo_rank=5 - sum(result["max_combo"] >= song[k + "_rank_combo"] for k in ("c", "b", "a", "s")),
        total_love=0,
        is_high_score=False,
        hi_score=result["score"],
        live_info=[dict(live_difficulty_id=song["id"])],
        base_reward_info=dict(
            game_coin=0,
            game_coin_reward_box_flag=False,
            player_exp=0,
            social_point=0,
            **{
                k: dict(before=info[a], after=info[a])
                for k, a in (
                    ("player_exp_unit_max", "unit_max"),
                    ("player_exp_friend_max", "friend_max"),
                    ("player_exp_lp_max", "energy_max"),
                )
            }
        ),
        reward_unit_list=dict(live_clear=[], live_rank=[], live_combo=[]),
        unit_list=[
            live_models.LiveRewardResponseUnitList.from_unit_data(x, position=i + 1, before_love=x.love).model_dump(
                mode="json"
            )
            for i, x in enumerate(full)
        ],
        next_level_info=[],
        effort_point=[],
        is_effort_point_visible=False,
        limited_effort_box=[],
        goal_accomp_info=dict(achieved_ids=[], rewards=[]),
        special_reward_info=[],
        daily_reward_info=[],
        accomplished_achievement_list=[],
        added_achievement_list=[],
        new_achievement_cnt=0,
        unaccomplished_achievement_cnt=0,
        unlocked_subscenario_ids=[],
        unlocked_multi_unit_scenario_ids=[],
        using_buff_info=[],
        museum_info=(await sm.museum.get_museum_info_data(c, u)).model_dump(mode="json"),
        present_cnt=await sm.reward.count_presentbox(c, u),
        is_suspended=result["failed"],
        event_info=dict(
            event_id=policy().event_id, event_point_info=point_info, event_reward_info=[], next_event_reward_info={}
        ),
        event_team_duty=mission,
        matching_user=await players(c, engine, view),
        end_wait_time=0,
        polling_interval=1,
        event_point_info=point_info,
        task_reward_list=[],
        test_free_play=await entry_is_free(c, rid, uid),
        server_timestamp=util.time(),
    )
    if configuration().get("rewards_enabled") and receipt["paid"] and not result["failed"]:
        native = await get_payload(c, rid, uid, "native_result")
        if not native:
            raise rooms.DutyError("缺少演唱会成绩，无法发放奖励")
        wire.update(
            await sm.basic_reward(
                c,
                u,
                dict(factor=factor, deck_json=json.dumps(frozen)),
                assets()[str(view["song"]["live_difficulty_id"])],
                native,
                reason="友情大合战演唱会奖励",
            )
        )
        gained = await rewards.point_awards(c, policy(), uid, total)
        mission_items = await rewards.mission_award(c, policy(), uid, rid, view)
        wire["event_team_duty"]["mission_reward"] = mission_items
        wire["event_team_duty"]["reward_list"] = mission_items
        wire["task_reward_list"] = mission_items
        wire["event_info"]["event_reward_info"] = gained
        wire["event_info"]["next_event_reward_info"] = await rewards.next_reward(c, total)
        await rewards.common_mission(c, policy(), uid)
        wire["present_cnt"] = await sm.reward.count_presentbox(c, u)
    wire = protocol.result_response(wire)
    await put_payload(c, rid, uid, "reward", wire)
    return wire


async def gameover_wire(c: Any, uid: int, view: dict, engine: rooms.Rooms | None = None) -> dict:
    """Native m_team/fail displays PT immediately, without calling endRoom.

    Show the frozen failure award, even if other humans are still playing.
    This is display only: Rooms settles the ledger exactly once for the room.
    """
    existing = await get_payload(c, view["room_id"], uid, "gameover")
    if existing:
        return existing
    u = await sm.user.get(c, uid)
    info = (await sm.user.get_user_info(c, u)).model_dump(mode="json")
    own = await progress(c, uid)
    receipt = view.get("receipt")
    breakdown = receipt.get("point_breakdown", {}) if receipt else {}
    gain = receipt["points"] if receipt else 0
    before = own["points"] - gain
    if not receipt and engine is not None:
        room = await engine._room(view["room_id"])
        seat = await engine._member(view["room_id"], uid)
        snapshot = json.loads(room["snapshot"])
        frozen_policy = rules.Rules.model_validate_json(rules.dump(snapshot["rules"]))
        cheer = await get_payload(c, view["room_id"], uid, "cheer_snapshot") or {"percent": 100}
        if seat["started_at"] is not None:
            breakdown = rules.point_breakdown(
                frozen_policy,
                rules.Song.model_validate_json(rules.dump(snapshot["song"])),
                {"failed": True},
                seat["factor"],
                1,
                100,
                cheer_percent=cheer["percent"],
            )
            gain = breakdown["points"]
    after = before + gain
    wire = dict(
        is_suspended=True,
        before_user_info=info,
        after_user_info=info,
        base_reward_info=dict(player_exp=0, game_coin=0, social_point=0),
        live_info=[dict(live_difficulty_id=view["song"]["live_difficulty_id"])],
        reward_unit_list=dict(live_clear=[], live_rank=[], live_combo=[]),
        daily_reward_info=[],
        accomplished_achievement_list=[],
        added_achievement_list=[],
        new_achievement_cnt=0,
        unaccomplished_achievement_cnt=0,
        event_info=dict(
            event_id=policy().event_id,
            event_point_info=dict(
                before_event_point=before,
                after_event_point=after,
                before_total_event_point=before,
                after_total_event_point=after,
                base_event_point=breakdown.get("base", 0),
                clear_event_point=gain,
                added_event_point=gain,
                event_point=gain,
                event_yell_rate=breakdown.get("cheer", 100) / 100,
                event_yell_percent=breakdown.get("cheer", 100),
                team_rank_rate=1,
                mission_rank_rate=1,
            ),
            event_reward_info=[],
            next_event_reward_info=(
                await rewards.next_reward(c, after) if configuration().get("rewards_enabled") else {}
            ),
        ),
        event_team_duty=dict(all_user_mission_value=0),
        server_timestamp=util.time(),
    )
    await put_payload(c, view["room_id"], uid, "gameover", wire)
    return wire


def checked(model: type[pydantic.BaseModel], raw: dict) -> Any:
    return model.model_validate({k: v for k, v in raw.items() if k in model.model_fields})


async def dispatch(c: Any, action: str, raw: dict) -> Wire:
    if not enabled():
        raise idol.error.IdolError(detail="友情大合战尚未开放，请使用0.5.0客户端", http_code=403)
    if action != "dutyInfo" and raw.get("event_id") != policy().event_id:
        raise idol.error.IdolError(detail="活动编号不匹配", http_code=403)
    try:
        await sm.friend.lock(c)
        if not await session_capable(c, remember=True):
            from . import team_duty_content

            if team_duty_content.current() and not await team_duty_content.ready(c):
                raise idol.error.IdolError(
                    detail="活动歌曲资源已更新，请完整重启游戏并完成资源下载后再进入友情大合战。", http_code=403
                )
            raise idol.error.IdolError(detail="请更新至0.5.0完整歌单版客户端后参加友情大合战", http_code=403)
        engine = make_rooms(c)
        await engine._lock()
        uid = c.token.user_id
        now = util.time()
        if action in ("dutyInfo", "top", "allUserMission"):
            own = await progress(c, uid)
            mission = await common_mission(c, uid, acknowledge=action == "allUserMission")
            status = dict(
                total_event_point=own["points"],
                event_point=own["points"],
                event_rank=await rewards.rank_of(c, policy(), uid) if configuration().get("rewards_enabled") else 0,
            )
            if action == "dutyInfo":
                difficulties = sorted(int(d) for d in configuration().get("lp_costs", {})) or sorted(
                    {song.difficulty for song in policy().songs}
                )
                return Wire(
                    dict(
                        base_info=dict(event_id=policy().event_id, asset_bgm_id=presentation_bgm(c), **status),
                        difficulty_list=[
                            dict(difficulty=d, capital_type=1, capital_value=base_lp(d)) for d in difficulties
                        ],
                        all_user_mission_count=(
                            len(rewards.reward_config()["common_goals"])
                            if configuration().get("rewards_enabled")
                            else 1
                        ),
                    )
                )
            if action == "allUserMission":
                return Wire(mission)
            # Entering the activity after a previous completed result releases only its active pointer.
            active = await engine.recover(uid, now)
            if active:
                await engine.abandon(active["room_id"], uid, now)
            cheer = await cheer_snapshot(c, uid)
            return Wire(
                dict(
                    event_id=policy().event_id,
                    event_status=status,
                    has_history=own["played"] > 0,
                    event_reward_info=(
                        await rewards.preview(c)
                        if configuration().get("rewards_enabled")
                        else dict(event_point=[], event_ranking=[], live_ranking=[])
                    ),
                    event_yell_unit_list=cheer_units(),
                    event_yell_unit_deck_detail=cheer["slots"],
                    event_yell_percent=cheer["percent"],
                    event_scenario=dict(progress=0, event_scenario_status=[]),
                    notice_list=[],
                    **mission
                )
            )
        if action in ("matching", "privateCreate", "privateJoin"):
            token = str(raw.get("entry_token", "")) if action == "privateJoin" else None
            if token is not None:
                room = await engine._one(db.room, db.room.c.instance == policy().instance, db.room.c.token == token)
                if not room:
                    raise rooms.PrivateRoomUnavailableError("房间号不存在或已失效")
                raw = raw | dict(difficulty=room["difficulty"])
            request = checked(protocol.MatchRequest, raw)
            decks = await deck_list(c, uid)
            key = hashlib.sha256(
                rules.dump(dict(action=action, command=raw.get("commandNum"), time=raw.get("timeStamp"))).encode()
            ).hexdigest()
            active = await engine._one(db.active, db.active.c.user_id == uid)
            replay = await engine._one(db.request, db.request.c.user_id == uid, db.request.c.key == key)
            view = await engine.enter(
                uid, request.difficulty, request.lp_factor, key, now, private=action != "matching", token=token
            )
            if active is None and replay is None:
                cost = base_lp(request.difficulty) * request.lp_factor
                await check_play_available(c, uid, cost)
                await put_payload(
                    c,
                    view["room_id"],
                    uid,
                    "billing",
                    dict(
                        cost=cost,
                        base_lp=base_lp(request.difficulty),
                        factor=request.lp_factor,
                        difficulty=request.difficulty,
                        phase="matching" if action == "matching" else "private_selection",
                    ),
                )
            if action == "matching":
                await charge_entry(c, view["room_id"], uid)
            if not await get_payload(c, view["room_id"], uid, "profile"):
                u = await sm.user.get(c, uid)
                profile = await sm.profile(c, u)
                profile["setting_award_id"] = u.active_award
                await put_payload(c, view["room_id"], uid, "profile", profile)
            if action != "matching":
                return Wire(
                    dict(
                        room_id=view["room_id"], entry_token=view["entry_token"] or token, difficulty=request.difficulty
                    )
                )
            return Wire(protocol.matching_response(view, decks) | await energy_status(c, uid))
        request = checked(protocol.RoomRequest, raw)
        rid = request.room_id
        room = await engine._one(db.room, db.room.c.id == rid, db.room.c.instance == policy().instance)
        member = await engine._one(db.seat, db.seat.c.room_id == rid, db.seat.c.user_id == uid)
        if room is None or member is None:
            # A late poll/selection may arrive after an unprepared member was
            # evicted. Use the client's normal return-to-event error path.
            raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_NO_ROOM)
        if room["state"] == "cancelled" and action not in ("privateClose", "privateLeave"):
            raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_NO_ROOM)
        if action in ("privateMakeMatch", "privateJoinMatch"):
            if not room["private"]:
                raise rooms.DutyError("此操作仅适用于私人房间")
            if action == "privateMakeMatch" and room["host_id"] != uid:
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_CANNOT_OPEN)
            if room["state"] == "private_lobby":
                if now >= room["deadline"]:
                    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_NO_ROOM)
                if action == "privateJoinMatch":
                    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_STATUS_UPDATED)
                if len(await engine._seats(rid)) < 2:
                    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_USER_NOT_ENOUGH)
            view = (
                await engine.launch_private(rid, uid, now)
                if action == "privateMakeMatch"
                else await engine.poll(rid, uid, now)
            )
            if view["state"] in ("cancelled", "evicted"):
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_NO_ROOM)
            response = protocol.matching_response(view, await deck_list(c, uid))
            if view["state"] in ("lobby", "ready", "playing"):
                await charge_entry(c, rid, uid)
            return Wire(response | dict(start_after=0) | await energy_status(c, uid))
        if action in ("privateLeave", "privateClose"):
            if action == "privateClose" and (await engine._room(rid))["host_id"] != uid:
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_CANNOT_LEAVE)
            if room["private"] and room["state"] not in ("private_lobby", "cancelled"):
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_CANNOT_LEAVE)
            await engine.leave(rid, uid)
            return Wire({})
        if action == "startWait":
            request = checked(protocol.PrepareRequest, raw)
            if room["state"] == "private_lobby":
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_STATUS_UPDATED)
            if room["state"] == "lobby" and member["deck"] is None and now >= room["deadline"]:
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_NO_ROOM)
            if room["private"] and room["state"] == "lobby":
                # Cached native private-room flow can omit privateJoinMatch.
                # A valid deck confirmation is also an entry confirmation, but
                # only after the server has opened selection. Debit once here.
                await charge_entry(c, rid, uid)
            await require_entry_charge(c, rid, uid)
            prior = await get_payload(c, rid, uid, "deck")
            if prior is None:
                deck, frozen = await prepare_deck(c, uid, request.deck_id)
                await put_payload(c, rid, uid, "deck", frozen)
                # A private room may freeze as soon as its last human prepares.
                # Persist the verified deck first so NPCs see every human's stats.
                await engine.prepare(rid, uid, deck, now)
            elif prior["deck_id"] != request.deck_id:
                raise rooms.DutyError("入房队伍不能中途更换")
            view = await engine.poll(rid, uid, now)
            if view["state"] in ("cancelled", "evicted"):
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_NO_ROOM)
            return Wire(await wait_wire(c, engine, view))
        if action in ("endWait", "privateStartWait"):
            view = await engine.poll(rid, uid, now)
            if view["state"] in ("cancelled", "evicted"):
                raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_MATCHING_NO_ROOM)
            wire = await wait_wire(c, engine, view)
            if action == "privateStartWait":
                wire.update(
                    start_flag=view["state"] != "private_lobby",
                    can_make_match=len(view["players"]) >= 2,
                    player_num=len(view["players"]),
                    skip_countdown=bool(raw.get("skip_countdown")),
                    start_after=0,
                )
            return Wire(wire)
        if action == "liveStart":
            return Wire(await live_start(c, engine, rid, uid))
        if action in ("liveEnd", "gameover"):
            request = checked(protocol.EndRequest, raw)
            view = await engine.submit(rid, uid, request.submission(failed=action == "gameover"), now)
            await put_payload(c, rid, uid, "native_result", request.model_dump())
            if action == "gameover":
                return Wire(await gameover_wire(c, uid, view, engine))
            return Wire(dict(end_flag=view["state"] == "settled", event_team_duty=dict(all_user_mission_value=0)))
        if action == "endRoom":
            view = await engine.poll(rid, uid, now)
            wire = await reward_wire(c, engine, rid, uid, view)
            await engine.acknowledge(rid, uid)
            return Wire(wire)
        if action == "historyDetail":
            view = await engine.poll(rid, uid, now)
            return Wire(await history_row(c, engine, view))
        raise rooms.DutyError("暂不支持该操作")
    except (rooms.DutyError, pydantic.ValidationError) as exc:
        join_errors = {
            rooms.RoomFullError: idol.error.ERROR_CODE_LIVE_MATCHING_ROOM_FULL,
            rooms.PrivateRoomUnavailableError: idol.error.ERROR_CODE_LIVE_MATCHING_NO_ROOM,
            rooms.PrivateRoomStartedError: idol.error.ERROR_CODE_LIVE_MATCHING_STATUS_UPDATED,
        }
        if action == "privateJoin" and type(exc) in join_errors:
            # The shipped Private.join success callback handles response_data.error_code
            # with a dismissible dialog. Raising still rolls back the request transaction.
            raise idol.error.IdolError(join_errors[type(exc)], status_code=200) from exc
        util.log(
            "Team Duty request rejected",
            dict(action=action, user_id=c.token.user_id, room_id=raw.get("room_id"), reason=str(exc)),
        )
        raise idol.error.IdolError(detail="友情大合战：操作未完成，请返回活动重试", http_code=403) from exc


async def history(c: Any, raw: dict) -> Wire:
    if not enabled() or not await session_capable(c) or raw.get("event_id") != policy().event_id:
        raise idol.error.IdolError(detail="活动暂未开放", http_code=403)
    page = raw.get("page", 1)
    if type(page) is not int or page < 1 or page > 10000:
        raise idol.error.IdolError(detail="页码不正确", http_code=403)
    rows = (
        (
            await c.db.main.execute(
                sqlalchemy.select(db.room)
                .join(db.seat, db.seat.c.room_id == db.room.c.id)
                .where(
                    db.room.c.instance == policy().instance,
                    db.seat.c.user_id == c.token.user_id,
                    db.room.c.state == "settled",
                )
                .order_by(db.room.c.id.desc())
                .offset((page - 1) * 20)
                .limit(21)
            )
        )
        .mappings()
        .all()
    )
    engine = make_rooms(c)
    items = [await history_row(c, engine, await engine._view(r["id"], c.token.user_id)) for r in rows[:20]]
    return Wire(dict(has_next=len(rows) > 20, room_list=items))


async def history_row(c: Any, engine: rooms.Rooms, view: dict) -> dict:
    if not view["result"]:
        raise rooms.DutyError("对局尚未结束")
    mission = protocol.matching_response(view, [])["event_team_duty"]
    mission.update(
        mission_rank=view["result"]["mission_rank"],
        mission_value=view["result"]["total"],
        # TeamGoalGaugeForm.update compares this with mission_goal in both
        # the history list and detail page; mission_value alone is not read.
        mission_result_value=view["result"]["total"],
    )
    return dict(
        room_id=view["room_id"],
        matching_user=await players(c, engine, view),
        live_list=[dict(live_difficulty_id=view["song"]["live_difficulty_id"])],
        mission=mission,
        bonus=protocol.support_response(view),
        insert_date=util.timestamp_to_datetime(view["result"]["settled_at"]),
    )

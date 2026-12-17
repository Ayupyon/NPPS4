"""Companion Match rewards, participation, and ranking receipts in the room transaction."""

import hashlib
import json

import sqlalchemy

from . import marathon
from . import reward
from . import team_duty_drops as drops
from . import user
from .. import idol
from .. import util
from ..config import config
from ..db import team_duty as db

from typing import Any


def reward_config() -> dict:
    from . import team_duty

    return team_duty.configuration()["rewards"]


def ledger_key(policy: Any) -> str:
    # room_id=0 is reserved for event-wide payloads; actual SQLite room IDs start at 1.
    return "rewards:" + hashlib.sha256(policy.instance.encode()).hexdigest()[:16]


async def ledger(c: Any, policy: Any, uid: int) -> dict:
    value = (
        await c.db.main.execute(
            sqlalchemy.select(db.payload.c.data).where(
                db.payload.c.room_id == 0, db.payload.c.user_id == uid, db.payload.c.kind == ledger_key(policy)
            )
        )
    ).scalar_one_or_none()
    return json.loads(value) if value else {"awards": {}}


async def save_ledger(c: Any, policy: Any, uid: int, value: dict) -> None:
    from . import team_duty

    await team_duty.put_payload(c, 0, uid, ledger_key(policy), value)


async def grant(
    c: Any, policy: Any, uid: int, state: dict, condition: dict, reason: str, *, live_drop: bool = False
) -> list[dict]:
    key = condition["id"]
    if key in state["awards"]:
        return []
    target = await user.get(c, uid)
    out = []
    for definition in condition["items"]:
        obj = await marathon.make_item(c, definition)
        message = "友情大合战 " + reason
        if live_drop and definition["type"] == "UNIT":
            delivered = await reward.deliver_live_item(c, target, obj, message, message)
            rows = [row for row, _ in delivered]
        else:
            await reward.add_item(c, target, obj, message, message)
            obj.reward_box_flag = True
            rows = [obj]
        for row in rows:
            entry = row.model_dump(mode="json", exclude_none=True)
            if "points" in condition:
                entry["required_event_point"] = condition["points"]
            out.append(entry)
    state["awards"][key] = dict(at=util.time(), items=out)
    return out


async def point_awards(c: Any, policy: Any, uid: int, points: int) -> list[dict]:
    state = await ledger(c, policy, uid)
    gained = []
    for condition in reward_config()["point_rewards"]:
        if condition["points"] <= points:
            # Milestone members are also delivered during live settlement. Only
            # real overflow belongs in the present box; keep each split row's PT.
            gained.extend(
                await grant(c, policy, uid, state, condition, str(condition["points"]) + " PT奖励", live_drop=True)
            )
    await save_ledger(c, policy, uid, state)
    return gained


async def mission_award(c: Any, policy: Any, uid: int, rid: int, view: dict) -> list[dict]:
    """Draw and grant once inside the caller's settlement transaction, including retries."""
    receipt = view["receipt"]
    if not receipt["paid"] or receipt["result"]["failed"]:
        return []
    state = await ledger(c, policy, uid)
    key = f"mission:{rid}"
    if key in state["awards"]:
        return state["awards"][key]["items"]
    definition = drops.draw(
        view["song"]["difficulty"], view["result"]["grade"], receipt.get("mission_drop_table", "none")
    )
    if definition is None:
        return []
    items = await grant(c, policy, uid, state, dict(id=key, items=[definition]), "歌曲任务奖励", live_drop=True)
    await save_ledger(c, policy, uid, state)
    return items


async def preview(c: Any) -> dict:
    result = {}
    for group, native in (
        ("point_rewards", "event_point"),
        ("point_rank_rewards", "event_ranking"),
        ("score_rank_rewards", "live_ranking"),
    ):
        values = []
        for condition in reward_config()[group]:
            item_list = await marathon.preview_items(c, condition["items"])
            for item, definition in zip(item_list, condition["items"], strict=True):
                # The native reward screen prepends every flagged unit to its
                # featured-card carousel. Only the event's featured SR belongs
                # there, not teachers, alpacas, or later copies of the same SR.
                item["image_display_flag"] = definition.get("image_display_flag", 0)
            values.append(
                dict(point_count=condition["points"], reward_list=item_list)
                if group == "point_rewards"
                else dict(rank_from=condition["from"], rank_to=condition["to"], reward_list=item_list)
            )
        result[native] = values
    return result


async def next_reward(c: Any, points: int) -> dict:
    condition = next((r for r in reward_config()["point_rewards"] if r["points"] > points), None)
    return (
        dict(event_point=condition["points"], rewards=await marathon.preview_items(c, condition["items"]))
        if condition
        else {}
    )


async def common_state(c: Any, policy: Any) -> dict:
    cumulative = reward_config().get("common_goal_mode", "per_stage") == "cumulative"
    stages = [
        dict(value=0, participants=set(), started_at=policy.start, ended_at=None)
        for _ in reward_config()["common_goals"]
    ]
    rows = (
        (
            await c.db.main.execute(
                sqlalchemy.select(db.room.c.result)
                .where(db.room.c.instance == policy.instance, db.room.c.state == "settled")
                .order_by(db.room.c.id)
            )
        )
        .scalars()
        .all()
    )
    results = sorted((json.loads(raw) for raw in rows), key=lambda r: r["settled_at"])
    index = 0
    total = 0
    for room in results:
        participants = [
            p for p in room["players"] if p["user_id"] is not None and p["paid"] and not p["result"]["failed"]
        ]
        score = sum(p["result"]["score"] for p in participants)
        total += score
        if index >= len(stages) or not participants:
            continue
        if cumulative:
            # Thresholds and displayed progress use the same event-wide total.
            # Carry excess score across every crossed stage, without enrolling a
            # player into the next stage when the score lands exactly on its start.
            while index < len(stages):
                current = stages[index]
                target = reward_config()["common_goals"][index]["goals"][-1]["value"]
                current["participants"].update(p["user_id"] for p in participants)
                current["value"] = min(total, target)
                if total < target:
                    break
                current["ended_at"] = room["settled_at"]
                index += 1
                if index < len(stages):
                    stages[index]["started_at"] = room["settled_at"]
                    stages[index]["value"] = total
                if total == target:
                    break
            continue
        current = stages[index]
        current["participants"].update(p["user_id"] for p in participants)
        current["value"] += score
        if current["value"] >= reward_config()["common_goals"][index]["goals"][-1]["value"]:
            current["ended_at"] = room["settled_at"]
            index += 1
            if index < len(stages):
                stages[index]["started_at"] = room["settled_at"]
    return dict(stages=stages, current=min(index, len(stages) - 1), total=total)


async def common_mission(c: Any, policy: Any, uid: int, *, acknowledge: bool = False) -> dict:
    computed = await common_state(c, policy)
    state = await ledger(c, policy, uid)
    missions = []
    for index, stage in enumerate(computed["stages"]):
        if index > computed["current"]:
            break
        played = uid in stage["participants"]
        goals = []
        for condition in reward_config()["common_goals"][index]["goals"]:
            achieved = stage["value"] >= condition["value"]
            if played and achieved:
                await grant(c, policy, uid, state, condition, f"共同目标{index + 1}")
            award = state["awards"].get(condition["id"])
            unseen = bool(award and not award.get("notified"))
            items = await marathon.preview_items(c, condition["items"])
            goals.append(dict(goal_value=condition["value"], achieved=achieved, now_achieved=unseen, reward=items[0]))
            if acknowledge and unseen:
                award["notified"] = True
        missions.append(
            dict(
                all_user_mission_id=index + 1,
                all_user_mission_type=1,
                title_num=index + 1,
                goal_value=goals[-1]["goal_value"],
                mission_value=stage["value"],
                current_value=stage["value"],
                accomplished_value=stage["value"],
                has_played=played,
                start_date=util.timestamp_to_datetime(stage["started_at"]),
                end_date=util.timestamp_to_datetime(stage["ended_at"] or policy.end),
                goal_list=list(reversed(goals)),
                achieved=stage["ended_at"] is not None,
                now_achieved=any(g["now_achieved"] for g in goals),
            )
        )
    await save_ledger(c, policy, uid, state)
    return dict(
        all_user_mission_total=computed["total"],
        all_user_mission=missions[-1],
        all_user_mission_list=list(reversed(missions)),
    )


async def rank_rows(c: Any, policy: Any, kind: str) -> list[dict]:
    if kind not in ("point", "score"):
        raise ValueError("invalid ranking kind")
    state = await ledger(c, policy, 0)
    if "rankings" in state:
        return state["rankings"][kind]
    column = db.progress.c.points if kind == "point" else db.progress.c.best_score
    rows = (
        (
            await c.db.main.execute(
                sqlalchemy.select(db.progress.c.user_id, column.label("score"))
                .where(db.progress.c.instance == policy.instance, db.progress.c.played > 0, column > 0)
                .order_by(column.desc(), db.progress.c.user_id)
            )
        )
        .mappings()
        .all()
    )
    return [dict(user_id=r["user_id"], score=r["score"], rank=i + 1) for i, r in enumerate(rows)]


async def rank_of(c: Any, policy: Any, uid: int) -> int:
    return next((r["rank"] for r in await rank_rows(c, policy, "point") if r["user_id"] == uid), 0)


async def finalize(c: Any, policy: Any) -> None:
    if util.time() < policy.end + policy.finish_grace:
        return
    active = (
        await c.db.main.execute(
            sqlalchemy.select(db.room.c.id)
            .where(db.room.c.instance == policy.instance, db.room.c.state.not_in(("settled", "cancelled")))
            .limit(1)
        )
    ).scalar_one_or_none()
    if active is not None:
        return
    state = await ledger(c, policy, 0)
    if state.get("finalized_at"):
        return
    rankings = {kind: await rank_rows(c, policy, kind) for kind in ("point", "score")}
    for kind, group in (("point", "point_rank_rewards"), ("score", "score_rank_rewards")):
        for row in rankings[kind]:
            condition = next((v for v in reward_config()[group] if v["from"] <= row["rank"] <= v["to"]), None)
            if condition:
                own = await ledger(c, policy, row["user_id"])
                await grant(
                    c,
                    policy,
                    row["user_id"],
                    own,
                    condition,
                    ("活动PT" if kind == "point" else "歌曲分数") + "排名奖励",
                )
                await save_ledger(c, policy, row["user_id"], own)
    computed = await common_state(c, policy)
    for uid in set().union(*(stage["participants"] for stage in computed["stages"])):
        await common_mission(c, policy, uid)
    state.update(rankings=rankings, finalized_at=util.time())
    await save_ledger(c, policy, 0, state)


async def ranking(c: Any, request: Any, kind: str, friends: bool = False) -> Any:
    from . import team_duty
    from . import team_duty_rooms

    await team_duty.sm.friend.lock(c)
    await team_duty_rooms.Rooms(c, team_duty.policy())._lock()
    policy = team_duty.policy()
    await finalize(c, policy)
    current = await user.get(c, c.token.user_id)
    values = await rank_rows(c, policy, kind)
    if friends:
        allowed = {current.id} | {
            r[0]
            for r in await c.db.main.execute(
                sqlalchemy.text(
                    "SELECT CASE WHEN user_a=:u THEN user_b ELSE user_a END FROM destiny_friend_pair WHERE accepted=1 AND (user_a=:u OR user_b=:u)"
                ),
                dict(u=current.id),
            )
        }
        values = [r for r in values if r["user_id"] in allowed]
    page = request.page or 0
    if request.id:
        index = next((i for i, r in enumerate(values) if r["user_id"] == request.id), 0)
        page = index // 20
    elif request.rank:
        page = (request.rank - 1) // 20
    if page < 0 or page > 100000:
        raise idol.error.IdolError(detail="无效的排行榜页码", http_code=422)
    items = []
    for row in values[max(0, page * 20 + min(request.buff, 0)) : (page + 1) * 20 + max(request.buff, 0)]:
        profile = await marathon.rank_profile(c, row["user_id"])
        if profile:
            items.append(dict(rank=row["rank"], score=row["score"], **profile))
    return team_duty.Wire(
        dict(
            page=page,
            rank=next((r["rank"] for r in values if r["user_id"] == current.id), 0),
            items=items,
            total_cnt=len(values),
            present_cnt=await reward.count_presentbox(c, current),
            server_timestamp=util.time(),
        )
    )


async def settle_pending(c: Any, engine: Any) -> None:
    """Persist rewards even when the client disconnects before endRoom."""
    from . import team_duty

    rows = (
        await c.db.main.execute(
            sqlalchemy.select(db.seat.c.room_id, db.seat.c.user_id)
            .join(db.room, db.room.c.id == db.seat.c.room_id)
            .where(
                db.room.c.instance == engine.policy.instance,
                db.room.c.state == "settled",
                db.seat.c.user_id.is_not(None),
                db.seat.c.started_at.is_not(None),
                ~sqlalchemy.exists(
                    sqlalchemy.select(db.payload.c.kind).where(
                        db.payload.c.room_id == db.seat.c.room_id,
                        db.payload.c.user_id == db.seat.c.user_id,
                        db.payload.c.kind == "reward",
                    )
                ),
            )
            .order_by(db.seat.c.room_id)
            .limit(100)
        )
    ).all()
    for rid, uid in rows:
        await team_duty.reward_wire(c, engine, rid, uid, await engine._view(rid, uid))
    await finalize(c, engine.policy)


async def detail(c: Any, request: Any) -> Any:
    from . import team_duty
    from . import team_duty_rooms

    await team_duty.sm.friend.lock(c)
    engine = team_duty_rooms.Rooms(c, team_duty.policy())
    await engine._lock()
    rows = (
        await c.db.main.execute(
            sqlalchemy.select(db.seat.c.room_id, db.seat.c.receipt)
            .join(db.room, db.room.c.id == db.seat.c.room_id)
            .where(
                db.room.c.instance == engine.policy.instance,
                db.room.c.state == "settled",
                db.seat.c.user_id == request.user_id,
                db.seat.c.started_at.is_not(None),
            )
            .order_by(db.room.c.id)
        )
    ).all()
    choices = [(rid, json.loads(raw)) for rid, raw in rows if raw]
    choices = [(rid, receipt) for rid, receipt in choices if not receipt["result"]["failed"]]
    if not choices:
        raise idol.error.IdolError(detail="尚无活动歌曲成绩", http_code=404)
    rid, receipt = max(choices, key=lambda row: row[1]["result"]["score"])
    play = await team_duty.get_payload(c, rid, request.user_id, "play")
    view = await engine._view(rid, request.user_id)
    score = receipt["result"]
    result = dict(
        user_id=request.user_id,
        score=score["score"],
        live_list=[
            dict(
                live_info=dict(
                    live_difficulty_id=view["song"]["live_difficulty_id"], is_random=False, ac_flag=0, swing_flag=0
                ),
                deck_info=play["live_list"][0]["deck_info"],
            )
        ],
        score_info=dict(
            score=score["score"],
            max_combo=score["max_combo"],
            **{key + "_cnt": score[key] for key in ("perfect", "great", "good", "bad", "miss")},
        ),
    )
    return team_duty.Wire(await marathon.ranking_detail_with_members(c, result))

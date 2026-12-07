"""Versioned Medley mission draws, evaluation and native mission descriptions."""

import hashlib
import json
import pathlib

from . import tables

TABLE_SHA256 = "8ab1c3f8bdb70261a1cc6da98f59ee295d984890533671c71ea6325b99f0dc33"
_data = pathlib.Path(__file__).with_name("missions_ww17.json").read_text(encoding="utf8")
if hashlib.sha256(_data.encode()).hexdigest() != TABLE_SHA256:
    raise ValueError("MF17 mission table digest mismatch")
TABLE = json.loads(_data)
KINDS = {3000: "coin", 3001: "loveca", 3002: "social", 1001: "unit", 3006: "sticker", 8000: "recovery"}


def draw(rows, rng):
    return rng.choices(rows, weights=[v["weight"] for v in rows], k=1)[0]


def assign(level, highest, now, rng):
    rules = TABLE["levels"][level - 1]
    first = level > highest
    return dict(
        level=level,
        started=now,
        plays=0,
        notice_pending=True,
        first=first,
        variant=draw(rules["variants"], rng),
        reward=draw(rules["first" if first else "regular"], rng),
    )


async def state(service, event_id):
    """Only called under the engine's actor/event write lock."""
    row = await service.db.get(tables.MissionState, (event_id, service.user_id))
    if row is None:
        row = tables.MissionState(
            event_id=event_id, user_id=service.user_id, highest=0, current=assign(1, 0, service.now, service.rng)
        )
        service.db.add(row)
        await service.db.flush()
    return row


def expired(current, now):
    seconds = current["variant"]["seconds"]
    return bool(seconds and now >= current["started"] + seconds)


def refresh(row, now, rng):
    if expired(row.current, now):
        row.current = assign(max(1, row.current["level"] - 1), row.highest, now, rng)


def describe(code, params):
    if code in (2, 4):
        label = "得分" if code == 2 else "连击"
        return f"{label}{'SABC'[params[0]-1]}以上"
    if code == 5:
        judgement = ("PERFECT", "GREAT以上", "GOOD以上")[params[0] - 1]
        return f"至少{params[2]}次{judgement}判定"
    if code == 8:
        return f"剩余体力{params[0]}以上"
    if code == 9:
        difficulty = ("简单", "普通", "困难", "专家")[params[1] - 1]
        return f"至少{params[2]}首{difficulty}以上"
    if code == 10:
        return "3首" if params[0] == 3 else f"至少{params[0]}首"
    raise ValueError("unknown MF mission condition")


def wire(current, now):
    v = current["variant"]
    selection, results = [], []
    for condition_id in v["ids"]:
        kind, params = TABLE["conditions"][str(condition_id)]
        (selection if kind in (9, 10) else results).append(describe(kind, params))
    prefix = "挑战" + "且".join(selection) if selection else ""
    if results:
        prefix += ("并以" if selection else "以") + " & ".join(results)
    return dict(
        level=current["level"],
        result=0,
        chance_count=v["attempts"],
        play_count=current["plays"],
        time_limit=v["seconds"],
        limit_date=max(0, current["started"] + v["seconds"] - now) if v["seconds"] else 0,
        achieved_count=0,
        achievement_count=1,
        achievement_type=1,
        achievement_condition_id_list=v["ids"],
        is_special=bool(v["seconds"]),
        description=prefix + "完成FES",
        first_clear_bonus=dict(reward_list=[], bonus_list=[]),
        clear_bonus=dict(reward_list=[], bonus_list=[]),
    )


def meets(current, session, rank):
    songs = session.snapshot["songs"]
    results = list(session.main_results)
    if session.encore_state == "cleared" and session.encore_result:
        results.append(session.encore_result)
    for i in current["variant"]["ids"]:
        kind, params = TABLE["conditions"][str(i)]
        if kind in (2, 4):
            field, limits = ("score", "score_limits") if kind == 2 else ("max_combo", "combo_limits")
            ok = rank(songs, sum(row[field] for row in results), limits) >= 5 - params[0]
        elif kind == 5:
            keys = ("perfect", "great", "good")[: params[0]]
            ok = sum(row[k] for row in results for k in keys) >= params[2]
        elif kind == 8:
            ok = bool(results and (results[-1]["remain_hp"] or 0) >= params[0])
        elif kind == 9:
            ok = sum(s["difficulty"] >= params[1] for s in songs) >= params[2]
        elif kind == 10:
            ok = len(songs) >= params[0]
        else:
            raise ValueError("unknown MF mission condition")
        if not ok:
            return False
    return True


async def settle(service, package, session, failed, rank):
    row = await state(service, session.event_id)
    current = session.snapshot["active_mission"]
    level = current["level"]
    plays = current["plays"] + 1
    timeout = expired(current, service.now)
    success = not (failed or timeout) and meets(current, session, rank)
    attempts = current["variant"]["attempts"]
    exhausted = timeout or bool(attempts and plays >= attempts)
    outcome = "success" if success else "failed" if exhausted else "continue"
    gift = None
    if success and current["first"]:
        reward = current["reward"]
        prize = dict(kind=KINDS[reward["add_type"]], item_id=reward["item_id"], amount=reward["amount"])
        gift = await service._deliver(
            session.event_id,
            session.id,
            f"mission:ww17:first:{level}",
            prize,
            f"{package.event.name} 等级 {level} 任务首次完成奖励",
            live_drop=True,
        )
        row.highest = max(level, row.highest)
    elif success:
        row.pending = current["reward"]
    if success or exhausted:
        next_level = min(level + 1, len(TABLE["levels"])) if success else max(1, level - 1)
        row.current = assign(next_level, row.highest, service.now, service.rng)
    else:
        row.current = dict(current, plays=plays, notice_pending=False)
    return dict(
        mission_id=level,
        level=level,
        play_count=plays,
        outcome=outcome,
        measured=int(success),
        pt=0,
        timed_out=timeout,
        finished_at=service.now,
        assigned=current,
        gift=gift,
        next_index=row.current["level"] - 1,
        attempts_used=row.current["plays"],
    )


def bonus_wire(bonus):
    return dict(
        event_festival_mission_reward_bonus_id=bonus["native_id"],
        bonus_id=bonus["code"],
        bonus_param=bonus["value"] if bonus["code"] == 8 else bonus["value"] / 100,
    )

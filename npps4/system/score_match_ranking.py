"""Score Match ranking snapshots and atomic reward ledgers."""

import copy
import hashlib
import json

import pydantic
import sqlalchemy

from .events import schedule
from . import marathon
from . import reward
from . import score_match
from . import user
from .. import idol

from typing import Any


class RankRequest(pydantic.BaseModel):
    event_id: pydantic.StrictInt = pydantic.Field(gt=0)
    page: pydantic.StrictInt | None = pydantic.Field(default=None, ge=0, le=100000)
    id: pydantic.StrictInt | None = pydantic.Field(default=None, ge=0)
    rank: pydantic.StrictInt | None = pydantic.Field(default=None, ge=1, le=2000000)
    buff: pydantic.StrictInt = pydantic.Field(default=0, ge=-20, le=20)


async def register_event(c: Any, p: Any):
    value = copy.deepcopy(p)
    value.pop("enabled", None)
    raw = score_match.dump(value)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    await score_match.sql(
        c,
        """INSERT INTO sif006_event
        (instance,event_id,rule_hash,rules,freeze_at) VALUES(:k,:id,:hash,:rules,:at) ON CONFLICT(instance) DO NOTHING""",
        k=p["instance"],
        id=p["event_id"],
        hash=digest,
        rules=raw,
        at=p["end"] + p["finish_grace_seconds"],
    )
    row = dict(
        (await score_match.sql(c, "SELECT * FROM sif006_event WHERE instance=:k", k=p["instance"])).mappings().one()
    )
    if row["rule_hash"] != digest:
        if row["frozen_at"] is not None or not schedule.compatible_update(
            p["instance"],
            json.loads(row["rules"]),
            json.loads(raw),
            {"name", "end", "close", "finish_grace_seconds", "phase2"},
        ):
            score_match.reject("published Score Match rules changed; use a new instance")
        row.update(rule_hash=digest, rules=raw, freeze_at=p["end"] + p["finish_grace_seconds"])
        await score_match.sql(
            c,
            "UPDATE sif006_event SET rule_hash=:h,rules=:r,freeze_at=:f WHERE instance=:k",
            h=digest,
            r=raw,
            f=row["freeze_at"],
            k=p["instance"],
        )
    return row


async def metric(c: Any, p: Any, uid: Any, before: Any, after: Any):
    for kind, column in [("point", "points"), ("rating", "rating")]:
        if before[column] != after[column]:
            await score_match.sql(
                c,
                """INSERT INTO sif006_metric_time VALUES(:k,:u,:kind,:t)
                ON CONFLICT(instance,user_id,kind) DO UPDATE SET at=excluded.at""",
                k=p["instance"],
                u=uid,
                kind=kind,
                t=score_match.now(),
            )


async def rows(c: Any, p: Any, kind: Any):
    if kind not in ("point", "rating"):
        raise ValueError("invalid ranking kind")
    frozen = (
        await score_match.sql(c, "SELECT frozen_at FROM sif006_event WHERE instance=:k", k=p["instance"])
    ).scalar()
    if frozen is not None:
        return [
            dict(user_id=r["user_id"], rank=r["rank"], score=r["score"], profile=json.loads(r["profile"]))
            for r in (
                await score_match.sql(
                    c,
                    """SELECT * FROM sif006_ranking_snapshot
                WHERE instance=:k AND kind=:kind ORDER BY rank""",
                    k=p["instance"],
                    kind=kind,
                )
            ).mappings()
        ]
    column = "points" if kind == "point" else "rating"
    data = (
        await score_match.sql(
            c,
            """SELECT p.* FROM sif006_progress p LEFT JOIN sif006_metric_time t
        ON t.instance=p.instance AND t.user_id=p.user_id AND t.kind=:kind
        WHERE p.instance=:k AND p.played>0 AND p.points>0
        ORDER BY p.""" + column + """ DESC,COALESCE(t.at,p.updated_at),p.user_id""",
            k=p["instance"],
            kind=kind,
        )
    ).mappings()
    return [dict(user_id=r["user_id"], rank=i + 1, score=r[column], profile=None) for i, r in enumerate(data)]


async def settle_due(c: Any):
    # Registered historical instances remain independently settleable.
    due = (
        (
            await score_match.sql(
                c,
                """SELECT * FROM sif006_event
        WHERE frozen_at IS NULL AND freeze_at<=:t ORDER BY freeze_at,instance""",
                t=score_match.now(),
            )
        )
        .mappings()
        .all()
    )
    for event in due:
        p = json.loads(event["rules"])
        # A room must reach its terminal state before either board can freeze.
        active = (
            await score_match.sql(
                c, "SELECT 1 FROM sif006_room WHERE instance=:k AND state!='final' LIMIT 1", k=p["instance"]
            )
        ).scalar()
        if active:
            continue
        for kind, key in [("point", "point_rank_rewards"), ("rating", "rating_rank_rewards")]:
            for row in await rows(c, p, kind):
                profile = await marathon.rank_profile(c, row["user_id"])
                if profile is None:
                    # Keep the numerical position stable even for an unavailable profile.
                    profile = dict(
                        user_data=dict(user_id=row["user_id"], name="Unavailable", level=1),
                        center_unit_info=None,
                        setting_award_id=0,
                    )
                await score_match.sql(
                    c,
                    "INSERT INTO sif006_ranking_snapshot VALUES(:k,:kind,:u,:rank,:score,:profile)",
                    k=p["instance"],
                    kind=kind,
                    u=row["user_id"],
                    rank=row["rank"],
                    score=row["score"],
                    profile=score_match.dump(profile),
                )
                tier = next((v for v in p[key] if v["from"] <= row["rank"] <= v["to"]), None)
                target = await user.get(c, row["user_id"])
                if tier is None or target is None:
                    continue
                exists = (
                    await score_match.sql(
                        c,
                        "SELECT 1 FROM sif006_rank_award WHERE instance=:k AND kind=:kind AND user_id=:u",
                        k=p["instance"],
                        kind=kind,
                        u=row["user_id"],
                    )
                ).scalar()
                if exists:
                    continue
                for it in tier["items"]:
                    await reward.add_item(
                        c,
                        target,
                        await marathon.make_item(c, it),
                        p["name"] + " " + ("活动PT排名" if kind == "point" else "SMpt排名"),
                        p["instance"] + " " + kind,
                    )
                await score_match.sql(
                    c,
                    "INSERT INTO sif006_rank_award VALUES(:k,:kind,:u,:rank,:items,:at)",
                    k=p["instance"],
                    kind=kind,
                    u=row["user_id"],
                    rank=row["rank"],
                    items=score_match.dump(tier["items"]),
                    at=score_match.now(),
                )
        await score_match.sql(
            c, "UPDATE sif006_event SET frozen_at=:t WHERE instance=:k", t=score_match.now(), k=p["instance"]
        )


async def response(c: Any, request: Any, kind: Any, friends: Any = False):
    await score_match.lock(c)
    p = score_match.event(request.event_id)
    await register_event(c, p)
    await score_match.sweep(c)
    await settle_due(c)
    current = await user.get_current(c)
    values = await rows(c, p, kind)
    if friends:
        allowed = (
            {
                v[0]
                for v in (
                    await score_match.sql(
                        c,
                        """SELECT CASE WHEN user_a=:u THEN user_b ELSE user_a END
            FROM destiny_friend_pair WHERE accepted=1 AND (user_a=:u OR user_b=:u)""",
                        u=current.id,
                    )
                )
            }
            | {current.id}
        )
        values = [v for v in values if v["user_id"] in allowed]
    has_id = request.id not in (None, 0)
    if (has_id and request.rank is not None) or (
        request.page not in (None, 0) and (has_id or request.rank is not None)
    ):
        score_match.reject("ambiguous ranking cursor")
    page = request.page or 0
    if has_id:
        i = next((i for i, v in enumerate(values) if v["user_id"] == request.id), None)
        if i is None:
            score_match.reject("player not ranked")
        page = i // 20
    if request.rank is not None:
        page = (request.rank - 1) // 20
    items = []
    for r in values[max(0, page * 20 + min(request.buff, 0)) : page * 20 + 20 + max(request.buff, 0)]:
        profile = r["profile"] or await marathon.rank_profile(c, r["user_id"])
        if profile and profile.get("center_unit_info"):
            items.append(dict(rank=r["rank"], score=r["score"], **profile))
    return score_match.Wire(
        dict(
            items=items,
            total_cnt=len(values),
            page=page,
            rank=next((r["rank"] for r in values if r["user_id"] == current.id), 0),
            present_cnt=await reward.count_presentbox(c, current),
        )
    )


async def decorate_top(c: Any, p: Any, data: Any):
    await register_event(c, p)
    await settle_due(c)
    uid = c.token.user_id
    for kind, field, key in [
        ("point", "event_status", "event_rank"),
        ("rating", "event_battle_rating_status", "rating_rank"),
    ]:
        data[field][key] = next((r["rank"] for r in await rows(c, p, kind) if r["user_id"] == uid), 0)
    for group, key in [("point_rank_rewards", "event_ranking"), ("rating_rank_rewards", "live_ranking")]:
        data["event_reward_info"][key] = [
            dict(rank_from=v["from"], rank_to=v["to"], reward_list=await marathon.preview_items(c, v["items"]))
            for v in p[group]
        ]
    data["ranking_frozen"] = (
        await score_match.sql(c, "SELECT frozen_at FROM sif006_event WHERE instance=:k", k=p["instance"])
    ).scalar() is not None
    data["rule_version"] = p["version"]
    return data


async def detail_live_id(c: Any, song: dict[str, Any]) -> int:
    """SM IDs can collide with different ordinary songs in the shared title view."""
    for query in (
        "SELECT MIN(live_difficulty_id) FROM normal_live_m WHERE live_setting_id=:s",
        "SELECT MIN(live_difficulty_id) FROM special_live_m WHERE live_setting_id=:s",
    ):
        value = (await c.db.live.execute(sqlalchemy.text(query), {"s": song["live_setting_id"]})).scalar()
        if value is not None:
            return int(value)
    raise idol.error.by_code(idol.error.ERROR_CODE_INVISIBLE_LIVE_INFO)


async def detail(c: Any, request: marathon.DetailRequest) -> "score_match.Wire":
    """Highest completed song in this instance, with its original play-time deck.

    SMpt ranks are not song scores. Reconstruct from immutable settled seats so
    existing plays are visible immediately, without backfilling player data.
    Equal scores keep the earliest room. LP multipliers do not multiply score.
    """
    p = score_match.event(request.event_id)
    candidates = (
        await score_match.sql(
            c,
            """SELECT r.id,r.snapshot,s.submission,s.deck_json FROM sif006_seat s
            JOIN sif006_room r ON r.id=s.room_id
            WHERE r.instance=:k AND s.user_id=:u AND s.started_at IS NOT NULL
            AND s.submission IS NOT NULL AND s.receipt IS NOT NULL AND s.deck_json IS NOT NULL
            ORDER BY r.id""",
            k=p["instance"],
            u=request.user_id,
        )
    ).mappings()
    best = None
    high = -1
    for candidate in candidates:
        result = json.loads(candidate["submission"])
        if result.get("is_suspended", True):
            continue
        score = sum(result[k] for k in ("score_smile", "score_cute", "score_cool"))
        if score > high:
            high, best = score, (candidate, result)
    if best is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_INVISIBLE_LIVE_INFO)
    candidate, result = best
    snapshot = json.loads(candidate["snapshot"])
    song = snapshot["song"]
    # Shared ranking/deck views must resolve a chart without a current room's
    # battle alias. Use its stable ordinary ID and retain the random flag.
    live_info = dict(
        live_difficulty_id=await detail_live_id(c, song),
        is_random=bool(song.get("random_flag", 0)),
        ac_flag=song.get("ac_flag", 0),
        swing_flag=song.get("swing_flag", 0),
    )
    deck = json.loads(candidate["deck_json"])["stats"]
    deck["live_difficulty_id"] = live_info["live_difficulty_id"]
    wire = dict(
        live_list=[dict(live_info=live_info, deck_info=deck)],
        score_info=dict(
            score=high,
            **{k: result[k] for k in ("max_combo", "perfect_cnt", "great_cnt", "good_cnt", "bad_cnt", "miss_cnt")}
        ),
    )
    return score_match.Wire(await marathon.ranking_detail_with_members(c, wire))

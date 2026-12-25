"""Native Score Match rooms and rewards. Request contexts own all gameplay transactions."""

import asyncio
import contextlib
import copy
import hashlib
import json
import math
import pathlib
import re
import secrets
import time

import pydantic
import sqlalchemy

from . import achievement
from . import advanced
from . import album
from . import effort
from . import friend
from . import live
from . import marathon
from . import museum
from . import reward
from . import reward_egg
from . import score_match_play as play
from . import score_match_ranking as ranking
from . import score_match_scoring as scoring
from . import unit
from . import user
from .events import schedule
from .. import const
from .. import idol
from .. import util
from ..config import config
from ..db import live as live_db
from ..db import main
from ..db import score_match as schema

from typing import Any

ROOT = pathlib.Path(config.ROOT_DIR)
# Native BattleRoomForm keeps a five-second countdown after a full roster arrives.
ROOM_ROSTER_LEAD_SECONDS = 5
# Reserved ledger key persists paid-entry recovery across server restarts.
RECOVERY_KEY = "score-match-recovery-v1"


# Separate versioned scoring revisions preserve the published event/reward ledger.
# New rooms freeze this document; an existing room keeps its original formula.
def shared_rules(name: str) -> dict:
    path = config.event_directory() / (name + ".json")
    return json.loads(path.read_bytes()) if path.is_file() else {}


SCORING = shared_rules("score_match_scoring")
PLAY_OPTIONS = shared_rules("score_match_play_options")
_rules_directory = config.event_directory().resolve()
TECHNICAL_SESSION_TTL = 21600
technical_sessions: dict[bytes, float] = {}


def refresh_shared_rules() -> None:
    global _rules_directory
    directory = config.event_directory().resolve()
    if directory != _rules_directory:
        scoring = shared_rules("score_match_scoring")
        play_options = shared_rules("score_match_play_options")
        SCORING.clear()
        SCORING.update(scoring)
        PLAY_OPTIONS.clear()
        PLAY_OPTIONS.update(play_options)
        _rules_directory = directory


def technical_capable(c: Any) -> bool:
    raw = c.raw_request_data
    raw = json.loads(raw) if isinstance(raw, (bytes, str)) else raw
    token = getattr(c, "token_text", None)
    key = hashlib.sha256(token.encode()).digest() if isinstance(token, str) and token else None
    timestamp = time.monotonic()
    if isinstance(raw, dict) and "score_match_technical" in raw:
        supported = type(raw["score_match_technical"]) is int and raw["score_match_technical"] == 1
        if key is not None:
            if supported:
                if key not in technical_sessions and len(technical_sessions) >= 4096:
                    technical_sessions.pop(min(technical_sessions, key=technical_sessions.get))
                technical_sessions[key] = timestamp
            else:
                technical_sessions.pop(key, None)
        return supported
    # Subsequent page/API wrappers can omit the extension marker. A login
    # session that explicitly advertised the dynamic TECHNICAL chart mapping
    # retains that capability. Never inherit it by user ID or from generic SM.
    seen = technical_sessions.get(key) if key is not None else None
    if seen is not None and timestamp - seen < TECHNICAL_SESSION_TTL:
        technical_sessions[key] = timestamp
        return True
    if key is not None:
        technical_sessions.pop(key, None)
    return False


def now() -> int:
    return util.time()


def handles(event_id: int) -> bool:
    return schedule.current().get(event_id, schedule.EventType.SCORE_MATCH) is not None


def dump(value: Any):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def reject(detail: Any):
    raise idol.error.IdolError(detail=detail, http_code=403)


async def sql(c: Any, text: Any, **params: Any):
    return await c.db.main.execute(sqlalchemy.text(text), params)


async def lock(c: Any):
    await friend.lock(c)


class Wire(pydantic.RootModel[dict]):
    pass


class ListWire(pydantic.RootModel[list]):
    pass


class EventRequest(pydantic.BaseModel):
    event_id: pydantic.StrictInt = pydantic.Field(gt=0)


class RecoverRequest(pydantic.BaseModel):
    acknowledge_room_id: pydantic.StrictInt | None = pydantic.Field(default=None, gt=0)


class MatchRequest(EventRequest):
    difficulty: pydantic.StrictInt = pydantic.Field(ge=1, le=6)

    @pydantic.field_validator("difficulty")
    @classmethod
    def supported_difficulty(cls: Any, value: int) -> int:
        if value not in (1, 2, 3, 4, 5, 6):
            raise ValueError("unsupported Score Match difficulty")
        return value

    lp_factor: pydantic.StrictInt = pydantic.Field(ge=1, le=4)


class RoomRequest(EventRequest):
    event_battle_room_id: pydantic.StrictInt = pydantic.Field(gt=0)
    chat_id: pydantic.StrictInt | pydantic.StrictStr = 0

    @pydantic.field_validator("chat_id")
    @classmethod
    def valid_chat(cls: Any, value: Any):
        if not re.fullmatch(r"[0-9]{1,6}(?:-[0-9]{1,6})?", str(value)):
            raise ValueError("invalid native stamp id")
        return value


class StartRequest(RoomRequest):
    unit_deck_id: pydantic.StrictInt = pydantic.Field(ge=1, le=100)
    lp_factor: pydantic.StrictInt = pydantic.Field(ge=1, le=4)


class EndRequest(RoomRequest):
    score_smile: pydantic.StrictInt = pydantic.Field(ge=0, le=100000000)
    score_cute: pydantic.StrictInt = pydantic.Field(ge=0, le=100000000)
    score_cool: pydantic.StrictInt = pydantic.Field(ge=0, le=100000000)
    max_combo: pydantic.StrictInt = pydantic.Field(ge=0)
    perfect_cnt: pydantic.StrictInt = pydantic.Field(ge=0)
    great_cnt: pydantic.StrictInt = pydantic.Field(ge=0)
    good_cnt: pydantic.StrictInt = pydantic.Field(ge=0)
    bad_cnt: pydantic.StrictInt = pydantic.Field(ge=0)
    miss_cnt: pydantic.StrictInt = pydantic.Field(ge=0)
    remain_hp: pydantic.StrictInt = pydantic.Field(ge=0, le=100000)
    love_cnt: pydantic.StrictInt = pydantic.Field(default=0, ge=0)
    seed: int | str | None = None
    key: int | str | None = None
    live_difficulty_id: int | None = None


def event(eid: Any):
    instance = schedule.current().get(eid, schedule.EventType.SCORE_MATCH)
    if (
        instance is None
        or not instance.rules.get("enabled", True)
        or ("download" in instance.options and instance.window.open_at > now())
    ):
        reject("Score Match is not enabled for this event")
    return instance.rules


async def progress(c: Any, uid: Any, p: Any):
    existing = (
        (await sql(c, "SELECT * FROM sif006_progress WHERE instance=:k AND user_id=:u", k=p["instance"], u=uid))
        .mappings()
        .first()
    )
    if existing is not None:
        return dict(existing)
    await sql(
        c,
        "INSERT INTO sif006_progress(instance,user_id,rating) VALUES(:k,:u,:r) ON CONFLICT(instance,user_id) DO NOTHING",
        k=p["instance"],
        u=uid,
        r=p["initial_rating"],
    )
    return dict(
        (await sql(c, "SELECT * FROM sif006_progress WHERE instance=:k AND user_id=:u", k=p["instance"], u=uid))
        .mappings()
        .one()
    )


async def cheer(c: Any, uid: Any, p: Any):
    slots = (
        (
            await sql(
                c,
                "SELECT * FROM sif006_cheer WHERE instance=:k AND user_id=:u ORDER BY position",
                k=p["instance"],
                u=uid,
            )
        )
        .mappings()
        .all()
    )
    rules = {r["unit_id"]: r for r in p["cheer_units"]}
    valid = []
    percent = 100
    for s in slots:
        card = await c.db.main.get(main.Unit, s["owning_id"])
        if card is None or card.user_id != uid or card.unit_id not in rules:
            continue
        master = await unit.get_unit_info(c, card.unit_id)
        r = rules[card.unit_id]
        value = r["rank_max_amount"] if card.rank >= master.rank_max else r["amount"]
        percent += value
        valid.append(dict(position=s["position"], unit_owning_user_id=card.id, unit_id=card.unit_id, amount=value))
    return percent, valid


async def save_cheer(c: Any, request: Any):
    await lock(c)
    p = event(request.event_id)
    uid = c.token.user_id
    if not p["start"] <= now() < p["end"]:
        reject("cheer editing is closed")
    slots = request.unit_deck_detail
    if (
        len(slots) > 5
        or len({s.position for s in slots}) != len(slots)
        or len({s.unit_owning_user_id for s in slots}) != len(slots)
    ):
        reject("duplicate cheer slot or instance")
    allowed = {r["unit_id"] for r in p["cheer_units"]}
    for s in slots:
        card = await c.db.main.get(main.Unit, s.unit_owning_user_id)
        if not 1 <= s.position <= 5 or card is None or card.user_id != uid or card.unit_id not in allowed:
            reject("unowned or ineligible cheer card")
    await sql(c, "DELETE FROM sif006_cheer WHERE instance=:k AND user_id=:u", k=p["instance"], u=uid)
    for s in slots:
        await sql(
            c,
            "INSERT INTO sif006_cheer VALUES(:k,:u,:s,:o)",
            k=p["instance"],
            u=uid,
            s=s.position,
            o=s.unit_owning_user_id,
        )


async def seats(c: Any, rid: Any):
    return [
        dict(x)
        for x in (await sql(c, "SELECT * FROM sif006_seat WHERE room_id=:r ORDER BY position", r=rid)).mappings()
    ]


async def getroom(c: Any, rid: Any):
    row = (await sql(c, "SELECT * FROM sif006_room WHERE id=:r", r=rid)).mappings().first()
    if row is None:
        reject("unknown room")
    return dict(row)


async def owned(c: Any, request: Any):
    p = event(request.event_id)
    r = await getroom(c, request.event_battle_room_id)
    snap = json.loads(r["snapshot"])
    if r["instance"] != p["instance"] or snap["rules"]["event_id"] != request.event_id:
        reject("wrong event instance")
    s = next((s for s in await seats(c, r["id"]) if s["user_id"] == c.token.user_id), None)
    if s is None:
        reject("not a participant")
    return r, s, snap


async def profile(c: Any, u: Any):
    center = await unit.get_unit_center(c, u, True)
    card = await unit.get_unit(c, center)
    full = (await unit.get_unit_data_full_info(c, card))[0]
    return dict(
        user_info=(await user.get_user_info(c, u)).model_dump(mode="json"),
        center_unit_info=full.model_dump(mode="json"),
        is_npc=False,
    )


def match_wire(r: Any):
    s = json.loads(r["snapshot"])
    info = dict(live_difficulty_id=s["song"]["id"])
    if s["song"].get("random_algorithm") or s["song"].get("score_match_chart_override"):
        song = s["song"]
        info["score_match_chart"] = {
            k: song[k]
            for k in (
                "live_setting_id",
                "stage_level",
                "asset_background_id",
                "c_rank_score",
                "b_rank_score",
                "a_rank_score",
                "s_rank_score",
                "random_flag",
                "difficulty",
            )
        } | {"live_difficulty_id": song["id"]}
    return Wire(dict(event_battle_room_id=r["id"], live_info=[info], capacity=4))


async def play_policy(c: idol.BasicSchoolIdolContext, rules: dict[str, Any]) -> dict[str, Any]:
    refresh_shared_rules()
    effective = play.policy(
        rules,
        PLAY_OPTIONS | ({"song_pool_mode": rules["song_pool_mode"]} if "song_pool_mode" in rules else {}),
        technical_capable(c),
    )
    technical = [song for song in effective["songs"] if song["difficulty"] == 5 and song.get("random_algorithm")]
    if technical:
        # Different charts of one track can carry different ratings. Only use
        # the native TECHNICAL rating for the same track and source beatmap.
        setting = live_db.LiveSetting
        query = sqlalchemy.select(
            setting.live_track_id, setting.notes_setting_asset, setting.stage_level, setting.asset_background_id
        ).where(setting.difficulty == 5, setting.live_track_id.in_({song["live_track_id"] for song in technical}))
        metadata = {
            (track, asset): (level, background) for track, asset, level, background in await c.db.live.execute(query)
        }
        play.apply_technical_metadata(effective, metadata)
    return effective


async def matching(c: idol.SchoolIdolUserParams, request: MatchRequest) -> Wire:
    await lock(c)
    p = event(request.event_id)
    await ranking.register_event(c, p)
    p = await play_policy(c, p)
    raw = c.raw_request_data
    raw = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    command = raw.get("commandNum")
    if type(command) not in (int, str) or len(str(command)) > 160 or not str(command):
        reject("invalid command identity")
    key = dump([raw.get("timeStamp"), command])
    payload = hashlib.sha256(dump(request.model_dump()).encode()).hexdigest()
    prior = (
        (await sql(c, "SELECT * FROM sif006_request WHERE user_id=:u AND request_key=:k", u=c.token.user_id, k=key))
        .mappings()
        .first()
    )
    if prior:
        if prior["payload_hash"] != payload:
            reject("conflicting matching retry")
        return Wire(json.loads(prior["response"]))

    async def remember(value: Any):
        await sql(
            c, "INSERT INTO sif006_request VALUES(:u,:k,:h,:j)", u=c.token.user_id, k=key, h=payload, j=dump(value.root)
        )
        return value

    await sweep(c)
    u = await user.get_current(c)
    active = (await sql(c, "SELECT room_id FROM sif006_active WHERE user_id=:u", u=u.id)).scalar()
    if active:
        r, s, _ = await owned(c, RoomRequest(event_id=request.event_id, event_battle_room_id=active))
        if r["difficulty"] != request.difficulty or s["factor"] != request.lp_factor:
            reject("resume existing entry before changing difficulty or LP")
        return await remember(match_wire(r))
    if not p["start"] <= now() < p["end"]:
        reject("matching closed")
    if await live.get_live_in_progress(c, u) is not None:
        reject("another live is in progress")
    if request.lp_factor not in p["allowed_factors"]:
        reject("unsupported LP factor")
    phase = 0 if p["song_pool_mode"] == "merged" else int(now() >= p["phase2"])
    if str(request.difficulty) not in p["lp"]:
        reject("difficulty is not open for this event")
    cost = p["lp"][str(request.difficulty)] * request.lp_factor
    if not user.has_energy(u, cost):
        # Native Battle.showDifficultyDialog handles 3402 with recoverFacade.
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_CURRENT_ENERGY)
    refresh_shared_rules()
    scoring_rules = (
        copy.deepcopy(SCORING) | {"event_instance": p["instance"]}
        if SCORING and SCORING.get("event_instance", p["instance"]) == p["instance"]
        else None
    )
    if scoring_rules and "5" in p["lp"]:
        scoring_rules["pt_base"]["5"] = scoring_rules["pt_base"]["4"]
    digest = hashlib.sha256(dump([p, scoring_rules] if scoring_rules else p).encode()).hexdigest()
    row = (
        (
            await sql(
                c,
                """SELECT * FROM sif006_room r WHERE instance=:k AND rule_hash=:h AND difficulty=:d AND phase=:p
        AND state='waiting' AND ready_deadline>:t AND (SELECT COUNT(*) FROM sif006_seat s WHERE s.room_id=r.id)<4 ORDER BY id LIMIT 1""",
                k=p["instance"],
                h=digest,
                d=request.difficulty,
                p=phase,
                t=now() + ROOM_ROSTER_LEAD_SECONDS,
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        pool = play.pool(p, request.difficulty, now())
        if not pool:
            reject("empty song pool")
        # matching() holds the database mutex until its context commits. The
        # bag lives in the room snapshot, so retries, joins and rollbacks cannot
        # consume extra songs, and a restart resumes the committed cycle.
        previous = (
            await sql(
                c,
                """SELECT r.snapshot FROM sif006_room r JOIN sif006_seat s ON s.room_id=r.id
                WHERE r.instance=:k AND r.difficulty=:d AND s.position=1 AND s.user_id=:u
                ORDER BY r.id DESC LIMIT 1""",
                k=p["instance"],
                d=request.difficulty,
                u=u.id,
            )
        ).scalar()
        song, rotation = play.rotation_draw(pool, json.loads(previous) if previous else None)
        rotation["host_user_id"] = u.id
        setting = await live.get_live_setting(c, song["live_setting_id"])
        chart = await live.get_live_info(c, song["id"], setting)
        if chart is None:
            reject("chart unavailable")
        notes = chart.model_dump(mode="json")
        random_info = None
        if song.get("random_algorithm"):
            seed = secrets.randbits(64)
            algorithm = song["random_algorithm"]
            try:
                notes["notes_list"] = play.randomize(notes["notes_list"], seed, algorithm)
            except ValueError as exc:
                raise ValueError(f"{song['notes_setting_asset']}: {exc}") from exc
            notes["is_random"] = True
            random_info = dict(
                algorithm=algorithm,
                seed=seed,
                chart_sha256=hashlib.sha256(dump(notes["notes_list"]).encode()).hexdigest(),
            )
        n = len(notes["notes_list"])
        npc = [
            dict(
                score_smile=secrets.randbelow(max(song["s_rank_score"], 1)) + song["a_rank_score"],
                score_cute=0,
                score_cool=0,
                max_combo=max(1, n - secrets.randbelow(max(2, n // 4))),
                is_suspended=False,
                is_full_combo=False,
            )
            for _ in range(4)
        ]
        if scoring_rules:
            host_progress = await progress(c, u.id, p)
            npc = scoring.sample_npcs(scoring_rules, host_progress["rating"], note_count=n)
        snap = dict(rules=copy.deepcopy(p), song=song, chart=notes, npc=npc, song_rotation=rotation)
        if scoring_rules:
            # Local fallback for an absent/failed host; successful songs still
            # use the community model's actual host score unchanged.
            snap["npc_failure_score_base"] = max(1, song["s_rank_score"])
        if random_info:
            snap["randomization"] = random_info
        if scoring_rules:
            snap["scoring"] = scoring_rules
        deadline = min(now() + p["matching_seconds"], p["end"])
        result = await sql(
            c,
            """INSERT INTO sif006_room(instance,rule_hash,difficulty,phase,state,created_at,ready_deadline,end_deadline,snapshot)
            VALUES(:k,:h,:d,:p,'waiting',:t,:rd,:ed,:s) RETURNING id""",
            k=p["instance"],
            h=digest,
            d=request.difficulty,
            p=phase,
            t=now(),
            rd=deadline,
            ed=min(deadline + p["live_seconds"], p["end"] + p["finish_grace_seconds"]),
            s=dump(snap),
        )
        r = await getroom(c, result.scalar_one())
    else:
        r = dict(row)
    members = await seats(c, r["id"])
    percent, chosen = await cheer(c, u.id, p)
    user.sub_energy(u, cost)
    entry_progress = await progress(c, u.id, p)
    entry_profile = await profile(c, u)
    entry_profile["_score_match_entry_rating"] = entry_progress["rating"]
    await sql(
        c,
        """INSERT INTO sif006_seat(room_id,user_id,position,factor,cost,profile,cheer_percent,cheer_json)
        VALUES(:r,:u,:pos,:f,:cost,:pr,:pc,:ch)""",
        r=r["id"],
        u=u.id,
        pos=len(members) + 1,
        f=request.lp_factor,
        cost=cost,
        pr=dump(entry_profile),
        pc=percent,
        ch=dump(chosen),
    )
    await sql(c, "INSERT INTO sif006_active VALUES(:u,:r)", u=u.id, r=r["id"])
    await remember_recovery(c, r["id"])
    return await remember(match_wire(r))


async def remember_recovery(c: Any, room_id: int) -> None:
    await sql(c, "DELETE FROM sif006_request WHERE user_id=:u AND request_key=:k", u=c.token.user_id, k=RECOVERY_KEY)
    await sql(
        c,
        "INSERT INTO sif006_request VALUES(:u,:k,:h,:j)",
        u=c.token.user_id,
        k=RECOVERY_KEY,
        h="recovery-v1",
        j=dump(dict(room_id=room_id)),
    )


async def acknowledge_recovery(c: Any, room_id: int) -> None:
    await sql(
        c,
        "DELETE FROM sif006_request WHERE user_id=:u AND request_key=:k AND response=:j",
        u=c.token.user_id,
        k=RECOVERY_KEY,
        j=dump(dict(room_id=room_id)),
    )


async def recover_login(c: idol.SchoolIdolUserParams, request: RecoverRequest) -> Wire:
    """Settle interrupted entries without opening the shipped client's unsafe login result UI."""
    result = await recover(c, request)
    if result.root.get("pending") and result.root.get("ready"):
        # Released clients call LiveResult.changeBackground before the live
        # scene exists at login, causing a nil dereference and a login loop.
        # recover() has already persisted the receipt, points and rewards.
        # Acknowledge only its presentation marker, in this same transaction;
        # leave the receipt/award ledger intact and let ordinary login resume.
        await acknowledge_recovery(c, result.root["matching_info"]["event_battle_room_id"])
        return Wire(dict(pending=False))
    return result


async def recover(c: idol.SchoolIdolUserParams, request: RecoverRequest) -> Wire:
    """Login-only recovery: an unfinished paid entry becomes a failed live once.

    The client invokes this before ordinary LiveStub.resume. Keep the receipt
    pending until its UI is acknowledged; never charge LP again on recovery.
    """
    await lock(c)
    saved = (
        await sql(
            c,
            "SELECT response FROM sif006_request WHERE user_id=:u AND request_key=:k",
            u=c.token.user_id,
            k=RECOVERY_KEY,
        )
    ).scalar()
    rid = json.loads(saved)["room_id"] if saved else None
    if rid is None and request.acknowledge_room_id is None:
        # Also recover entries created by a client/server predating this fix.
        rid = (await sql(c, "SELECT room_id FROM sif006_active WHERE user_id=:u", u=c.token.user_id)).scalar()
        if rid is not None:
            await remember_recovery(c, rid)
    if rid is None:
        return Wire(dict(pending=False))
    r = await getroom(c, rid)
    snap = json.loads(r["snapshot"])
    s = next(x for x in await seats(c, rid) if x["user_id"] == c.token.user_id)
    if request.acknowledge_room_id is not None:
        if request.acknowledge_room_id != rid or r["state"] != "final" or not s["receipt"]:
            reject("recovery receipt not ready")
        await acknowledge_recovery(c, rid)
        return Wire(dict(pending=False))
    if not s["submission"]:
        result = dict(
            score_smile=0,
            score_cute=0,
            score_cool=0,
            max_combo=0,
            perfect_cnt=0,
            great_cnt=0,
            good_cnt=0,
            bad_cnt=0,
            miss_cnt=0,
            remain_hp=0,
            is_suspended=True,
            is_abandoned=True,
        )
        await sql(
            c,
            "UPDATE sif006_seat SET submission=:j WHERE room_id=:r AND user_id=:u",
            j=dump(result),
            r=rid,
            u=c.token.user_id,
        )
        if r["state"] == "final":
            # A worker may already have sealed an absent player's zero-credit
            # receipt. Settle this newly explicit failure only for this player.
            await finalize(c, r, await seats(c, rid), late_user_id=c.token.user_id)
            r = await getroom(c, rid)
    r = await advance(c, r)
    s = next(x for x in await seats(c, rid) if x["user_id"] == c.token.user_id)
    matching_info = match_wire(r).root | dict(event_id=snap["rules"]["event_id"])
    result = dict(
        pending=True,
        ready=r["state"] == "final",
        matching_info=matching_info,
        deck_id=json.loads(s["deck_json"])["deck_id"] if s["deck_json"] else 0,
        is_suspended=bool(json.loads(s["submission"])["is_suspended"]),
        polling_interval=snap["rules"]["poll_seconds"],
    )
    if result["ready"]:
        result["receipt"] = (await receipt_wire(c, r, s, snap)).root
        center = json.loads(s["profile"]).get("center_unit_info")
        if center:
            result["receipt"]["_score_match_center_unit"] = center
        # Login already has current LP. Do not rewind it to an old receipt's
        # before/after snapshot after hours of regeneration.
        result["receipt"]["after_user_info"] = (
            await user.get_user_info(c, await user.get(c, c.token.user_id))
        ).model_dump(mode="json")
    return Wire(result)


async def advance(c: Any, r: Any):
    if r["state"] == "final":
        return r
    members = await seats(c, r["id"])
    t = now()
    if r["state"] == "waiting" and (
        t >= r["ready_deadline"] - ROOM_ROSTER_LEAD_SECONDS
        or len(members) == 4
        and all(s["ready"] for s in members)
        or all(s["submission"] is not None for s in members)
    ):
        await sql(c, "UPDATE sif006_room SET state='playing' WHERE id=:r", r=r["id"])
        r = await getroom(c, r["id"])
    finished = all(s["submission"] is not None for s in members)
    # An abandoned matcher must not finish other humans who are still choosing
    # their deck. Only a completed song establishes that unstarted seats can
    # be treated as absent (preserving the normal no-wait result behavior).
    if "scoring" in json.loads(r["snapshot"]) and any(
        s["submission"] and not json.loads(s["submission"])["is_suspended"] for s in members
    ):
        finished = all(s["submission"] is not None or s["started_at"] is None for s in members)
    if r["state"] == "playing" and (t >= r["end_deadline"] or finished):
        await finalize(c, r, members)
        r = await getroom(c, r["id"])
    return r


async def sweep(c: Any):
    # Called by requests and a server lifespan ticker, never extends deadlines.
    rows = (
        (
            await sql(
                c,
                "SELECT * FROM sif006_room WHERE state!='final' AND (ready_deadline<=:roster_t OR end_deadline<=:t)",
                t=now(),
                roster_t=now() + ROOM_ROSTER_LEAD_SECONDS,
            )
        )
        .mappings()
        .all()
    )
    for r in rows:
        await advance(c, dict(r))


def npc_profile(position: int, initial_rating: int, sampled: dict[str, Any] | None = None) -> dict[str, Any]:
    # Native room forms render an icon for NPCs as well as human players.
    # Negative display IDs cannot be mistaken for the local user's positive ID.
    # CN game_mater.db_: strings_m/user_default_name, IDs 1, 2, 3, 5.
    names = ("认真的同学", "开朗的同学", "温柔的同学", "充满期待的同学")
    return dict(
        is_npc=True,
        npc_info=dict(npc_id=-position, name=names[position - 1], level=1),
        center_unit_info=dict(
            unit_id=sampled["unit_id"] if sampled else position,
            level=1,
            rank=1,
            display_rank=1,
            is_rank_max=False,
            is_love_max=False,
            is_level_max=False,
            is_signed=False,
        ),
        event_battle_rating_status=dict(
            rating=sampled["rating"] if sampled else initial_rating, evaluation=0, rating_rank=0
        ),
    )


async def wire_players(c: Any, r: Any):
    snap = json.loads(r["snapshot"])
    p = snap["rules"]
    members = await seats(c, r["id"])
    out = []
    point_ranks = {row["user_id"]: row["rank"] for row in await ranking.rows(c, p, "point")}
    rating_ranks = {row["user_id"]: row["rank"] for row in await ranking.rows(c, p, "rating")}
    for s in members:
        pr = json.loads(s["profile"])
        entry_rating = pr.pop("_score_match_entry_rating", None)
        prog = await progress(c, s["user_id"], p)
        pr.update(
            chat_id=s["chat_id"],
            event_status=dict(total_event_point=prog["points"], event_rank=point_ranks.get(s["user_id"], 0)),
            event_battle_rating_status=dict(
                rating=entry_rating if "scoring" in snap and entry_rating is not None else prog["rating"],
                evaluation=0,
                rating_rank=rating_ranks.get(s["user_id"], 0),
            ),
        )
        out.append(pr)
    if r["state"] != "waiting":
        for i in range(len(out), 4):
            out.append(npc_profile(i + 1, p["initial_rating"], snap["npc"][i] if "scoring" in snap else None))
    return out


async def wait(c: Any, request: Any, ending: Any):
    await lock(c)
    r, s, snap = await owned(c, request)
    r = await advance(c, r)
    if not ending and r["state"] == "waiting":
        await sql(
            c,
            "UPDATE sif006_seat SET ready=1,chat_id=:chat WHERE room_id=:r AND user_id=:u",
            chat=str(request.chat_id),
            r=r["id"],
            u=s["user_id"],
        )
    r = await advance(c, r)
    members = await seats(c, r["id"])
    return Wire(
        dict(
            matching_user=await wire_players(c, r),
            capacity=4,
            battle_player_num=4 if r["state"] != "waiting" else sum(x["ready"] for x in members),
            start_flag=r["state"] != "waiting",
            ended_flag=r["state"] == "final",
            start_wait_time=max(0, r["ready_deadline"] - now()),
            end_wait_time=max(0, r["end_deadline"] - now()),
            polling_interval=snap["rules"]["poll_seconds"],
        )
    )


async def start_wait(c: idol.SchoolIdolUserParams, request: RoomRequest) -> Wire:
    return await wait(c, request, False)


async def end_wait(c: idol.SchoolIdolUserParams, request: RoomRequest) -> Wire:
    return await wait(c, request, True)


class NoGuestCalculator(advanced.TeamStatCalculator):
    async def apply_leader_stats(self: Any, players: Any, stats: Any, leader: Any):
        if leader is None:
            return [type(s)() for s in stats]
        return await super().apply_leader_stats(players, stats, leader)


async def live_start(c: idol.SchoolIdolUserParams, request: StartRequest) -> Wire:
    await lock(c)
    r, s, snap = await owned(c, request)
    if s["factor"] != request.lp_factor:
        reject("LP factor differs from entry")
    if s["play_json"]:
        if json.loads(s["deck_json"])["deck_id"] != request.unit_deck_id:
            reject("deck differs from original liveStart")
        return Wire(json.loads(s["play_json"]))
    r = await advance(c, r)
    if r["state"] != "playing" or not s["ready"] or now() >= r["end_deadline"]:
        reject("room is not ready for this player")
    u = await user.get_current(c)
    deck = await unit.load_unit_deck(c, u, request.unit_deck_id)
    if not deck or len(deck[1]) != 9 or 0 in deck[1] or len(set(deck[1])) != 9:
        reject("complete nine-member deck required")
    cards = [await unit.get_unit(c, x) for x in deck[1]]
    for card in cards:
        if card is None or card.user_id != u.id or not card.active:
            reject("invalid deck ownership or state")
    stats = await NoGuestCalculator(c).get_live_stats(
        request.unit_deck_id, cards, None, (await museum.get_museum_info_data(c, u)).parameter
    )
    song = snap["song"]
    limits = [0, song["c_rank_score"], song["b_rank_score"], song["a_rank_score"], song["s_rank_score"]]
    wire = dict(
        rank_info=[
            dict(rank=5 - i, rank_min=v, rank_max=limits[i + 1] - 1 if i < 4 else 0) for i, v in enumerate(limits)
        ],
        energy_full_time=util.timestamp_to_datetime(u.energy_full_time),
        over_max_energy=u.over_max_energy,
        available_live_resume=False,
        live_list=[dict(live_info=snap["chart"], deck_info=stats.model_dump(mode="json"))],
        live_clear_cnt=0,
        is_marathon_event=False,
        no_skill=False,
        can_activate_effect=True,
    )
    frozen = dict(deck_id=request.unit_deck_id, owning_ids=deck[1], stats=stats.model_dump(mode="json"))
    await sql(
        c,
        "UPDATE sif006_seat SET started_at=:t,deck_json=:d,play_json=:p WHERE room_id=:r AND user_id=:u",
        t=now(),
        d=dump(frozen),
        p=dump(wire),
        r=r["id"],
        u=u.id,
    )
    return Wire(wire)


async def submit(c: Any, request: Any, failed: Any = False):
    await lock(c)
    r, s, snap = await owned(c, request)
    payload = request.model_dump(exclude={"chat_id", "seed", "key"})
    payload["is_suspended"] = failed
    if s["submission"]:
        previous = json.loads(s["submission"])
        previous.pop("is_late", None)
        if previous != payload:
            reject("conflicting result already submitted")
        return Wire({})
    modern = "scoring" in snap
    late = modern and (r["state"] == "final" or now() >= r["end_deadline"])
    if s["started_at"] is None or (r["state"] != "playing" and not late) or (now() >= r["end_deadline"] and not modern):
        reject("result outside valid live session")
    n = len(snap["chart"]["notes_list"])
    judged = sum(getattr(request, k + "_cnt") for k in ("perfect", "great", "good", "bad", "miss"))
    if judged > n or (not failed and judged != n) or request.max_combo > judged - request.miss_cnt - request.bad_cnt:
        reject("invalid judgments or combo")
    if not failed and request.remain_hp <= 0:
        reject("successful live requires HP")
    if request.live_difficulty_id is not None and request.live_difficulty_id != snap["song"]["id"]:
        reject("wrong chart")
    if request.love_cnt > n:
        reject("invalid bond count")
    # Minimum elapsed time from issued chart; coarse upper score bound only.
    if not failed and now() - s["started_at"] < max(
        1, int(max(x["timing_sec"] for x in snap["chart"]["notes_list"])) - 5
    ):
        reject("result arrived before chart completion")
    if request.score_smile + request.score_cute + request.score_cool > n * 100000:
        reject("score outside test bounds")
    if late:
        payload["is_late"] = True
    await sql(
        c,
        "UPDATE sif006_seat SET submission=:j WHERE room_id=:r AND user_id=:u",
        j=dump(payload),
        r=r["id"],
        u=s["user_id"],
    )
    if late and r["state"] == "final":
        # Previously absent users kept their SMpt. A later explicit submission
        # now receives fourth place, without recrediting anybody else.
        await finalize(c, r, await seats(c, r["id"]), late_user_id=s["user_id"])
    else:
        if modern and not failed and not late:
            deadline = min(r["end_deadline"], now() + snap["scoring"]["result_wait_seconds"])
            await sql(c, "UPDATE sif006_room SET end_deadline=:t WHERE id=:r", t=deadline, r=r["id"])
            r = dict(r, end_deadline=deadline)
        await advance(c, r)
    return Wire({})


async def live_end(c: idol.SchoolIdolUserParams, request: EndRequest) -> Wire:
    return await submit(c, request)


async def gameover(c: idol.SchoolIdolUserParams, request: EndRequest) -> Wire:
    await submit(c, request, True)
    # Native $battleGameover observers run before the success callback. They
    # dereference event_info and after_user_info even for an acknowledgement.
    # Leave PT/rewards empty: endRoom delivers the shared room's final receipt.
    u = await user.get(c, c.token.user_id)
    return Wire(
        dict(
            is_suspended=True,
            event_info=dict(event_id=request.event_id, event_point_info={}, event_reward_info=[]),
            after_user_info=(await user.get_user_info(c, u)).model_dump(mode="json"),
            server_timestamp=now(),
        )
    )


async def basic_reward(c: Any, u: Any, s: Any, snap: Any, result: Any, *, reason: str | None = None):
    """Direct system calls, never a nested live/reward or ordinary clear record."""
    from ..game import live as models

    before = await user.get_user_info(c, u)
    song = snap["song"]
    f = s["factor"]
    score = sum(result[k] for k in ("score_smile", "score_cute", "score_cool"))
    grade = 5 - sum(score >= song[k + "_rank_score"] for k in ("c", "b", "a", "s"))
    combo = 5 - sum(result["max_combo"] >= song[k + "_rank_combo"] for k in ("c", "b", "a", "s"))
    # MASTER uses the EXPERT reward tier in this local event policy.
    reward_tier = min(song["difficulty"], 4) - 1
    exp = const.LIVE_EXP_DROP[reward_tier] * f
    if grade == 5:
        exp = math.ceil(exp / 2)
    gold = const.LIVE_GOLD_DROP[reward_tier][grade - 1] * f
    levels = await user.add_exp(c, u, exp)
    u.game_coin += gold
    drops = dict(live_clear=[], live_rank=[], live_combo=[])
    count = await unit.count_units(c, u, True)
    for key, eligible in [("live_clear", True), ("live_rank", grade < 5), ("live_combo", combo < 5)]:
        if eligible:
            uid = await config.get_live_unit_drop_protocol().get_live_drop_unit(song["live_setting_id"], c)
            d = await unit.quick_create_by_unit_add(c, u, uid)
            count = await unit.process_quick_add(
                c,
                u,
                d,
                current_unit_count=count,
                reason_jp=reason or "スコアマッチ報酬",
                reason_en=reason or "Score Match reward",
                expire=now() + const.COMMON_UNIT_EXPIRY,
            )
            drops[key].append(d.as_item_reward.model_dump(mode="json"))
    frozen = json.loads(s["deck_json"])
    cards = [await unit.get_unit(c, x) for x in frozen["owning_ids"]]
    if any(x is None or x.user_id != u.id for x in cards):
        reject("frozen deck unavailable for settlement")
    masters = [await unit.get_unit_info(c, x.unit_id) for x in cards]
    rarities = [await unit.get_unit_rarity(c, x.rarity) for x in masters]
    before_love = [x.love for x in cards]
    maximum = [
        ra.after_love_max if ca.rank == ma.rank_max else ra.before_love_max
        for ca, ma, ra in zip(cards, masters, rarities)
    ]
    love = min(result.get("love_cnt", 0), len(snap["chart"]["notes_list"])) * f
    after_love, _ = unit._get_added_love(love, before_love, maximum)
    for card, old, new, rarity in zip(cards, before_love, after_love, rarities):
        card.love = new
        await album.update(
            c, u, card.unit_id, love_max=new >= rarity.after_love_max, favorite_point=album.Increment(new - old)
        )
    song_category = None
    if reward_egg.get_policy() is not None:
        song_category = (await live.get_live_track_info(c, song["live_track_id"])).member_category
    c._egg_action = "live"
    c._egg_song_category = song_category
    try:
        eggs, offer = await effort.settle_live(c, u, score * f, song_category)
        await effort.grant_box_rewards(c, u, eggs, reason or "スコアマッチ報酬", reason or "Score Match reward")
    finally:
        c._egg_action = None
        c._egg_song_category = None
    goals = await achievement.check(
        c,
        u,
        achievement.AchievementUpdateLiveClear(
            live_track_id=song["live_track_id"],
            difficulty=song["difficulty"],
            attribute=song["attribute_icon_id"],
            score_rank=grade,
            combo_rank=combo,
            swing=bool(song["swing_flag"]),
            team_unit_ids=tuple(card.unit_id for card in cards),
            team_unit_type_ids=tuple(master.unit_type_id for master in masters),
        ),
        daily_only=True,
    )
    completed_rewards = await advanced.fixup_achievement_reward(
        c, u, [await achievement.get_achievement_rewards(c, goal) for goal in goals.accomplished]
    )
    new_rewards = await advanced.fixup_achievement_reward(
        c, u, [await achievement.get_achievement_rewards(c, goal) for goal in goals.new]
    )
    await achievement.process_achievement_reward(c, u, goals.accomplished, completed_rewards)
    full = [(await unit.get_unit_data_full_info(c, x))[0] for x in cards]
    after = await user.get_user_info(c, u)
    return dict(
        before_user_info=before.model_dump(mode="json"),
        after_user_info=after.model_dump(mode="json"),
        rank=grade,
        combo_rank=combo,
        total_love=love,
        is_high_score=False,
        hi_score=score,
        live_info=[dict(live_difficulty_id=song["id"])],
        base_reward_info=dict(
            game_coin=gold,
            game_coin_reward_box_flag=False,
            player_exp=exp,
            social_point=0,
            **{
                key: dict(before=getattr(before, attr), after=getattr(after, attr))
                for key, attr in [
                    ("player_exp_unit_max", "unit_max"),
                    ("player_exp_friend_max", "friend_max"),
                    ("player_exp_lp_max", "energy_max"),
                ]
            },
        ),
        reward_unit_list=drops,
        unit_list=[
            models.LiveRewardResponseUnitList.from_unit_data(x, position=i + 1, before_love=before_love[i]).model_dump(
                mode="json"
            )
            for i, x in enumerate(full)
        ],
        next_level_info=[x.model_dump(mode="json") for x in levels],
        effort_point=[x.model_dump(mode="json", exclude_none=True) for x in eggs],
        is_effort_point_visible=True,
        limited_effort_box=offer,
        goal_accomp_info=dict(achieved_ids=[], rewards=[]),
        special_reward_info=[],
        daily_reward_info=[],
        accomplished_achievement_list=[
            goal.model_dump(mode="json", exclude_none=True)
            for goal in await achievement.to_game_representation(c, goals.accomplished, completed_rewards)
        ],
        unaccomplished_achievement_cnt=await achievement.get_achievement_count(c, u, False),
        added_achievement_list=[
            goal.model_dump(mode="json", exclude_none=True)
            for goal in await achievement.to_game_representation(c, goals.new, new_rewards)
        ],
        new_achievement_cnt=len(goals.new),
        unlocked_subscenario_ids=[],
        unlocked_multi_unit_scenario_ids=[],
        using_buff_info=[],
        museum_info=(await museum.get_museum_info_data(c, u)).model_dump(mode="json"),
        present_cnt=await reward.count_presentbox(c, u),
    )


async def finalize(c: Any, r: Any, members: Any, *, late_user_id: int | None = None):
    snap = json.loads(r["snapshot"])
    p = snap["rules"]
    modern = snap.get("scoring")
    if modern:
        players = scoring.result_players(snap, members)
    else:
        players = []
        empty = dict(score_smile=0, score_cute=0, score_cool=0, max_combo=0, is_suspended=True, is_full_combo=False)
        for s in members:
            value = json.loads(s["submission"]) if s["submission"] else dict(empty)
            value["is_full_combo"] = not value["is_suspended"] and value["max_combo"] == len(
                snap["chart"]["notes_list"]
            )
            players.append(dict(position=s["position"], user_id=s["user_id"], result=value))
        for i in range(len(players), 4):
            players.append(dict(position=i + 1, user_id=None, result=snap["npc"][i]))
        players.sort(
            key=lambda x: (
                x["result"]["is_suspended"],
                -sum(x["result"][k] for k in ("score_smile", "score_cute", "score_cool")),
                x["position"],
            )
        )
        for rank, pl in enumerate(players, 1):
            pl["result"]["battle_rank"] = rank
    entry_ratings = [json.loads(s["profile"]).get("_score_match_entry_rating", p["initial_rating"]) for s in members]
    if modern:
        entry_ratings.extend(snap["npc"][i]["rating"] for i in range(len(members), 4))
    # All four results and ALL personal credits commit together, even for an
    # offline participant who never opens endRoom. Any failure rolls everything back.
    final = json.loads(r["final_json"]) if late_user_id is not None else []
    for pl in players:
        if late_user_id is not None and pl["user_id"] != late_user_id:
            continue
        if pl["user_id"] is None:
            sampled = snap["npc"][pl["position"] - 1] if modern else None
            final.append(npc_profile(pl["position"], p["initial_rating"], sampled) | dict(result=pl["result"]))
            continue
        s = next(x for x in members if x["user_id"] == pl["user_id"])
        pr = json.loads(s["profile"])
        own_entry_rating = pr.pop("_score_match_entry_rating", p["initial_rating"])
        res = pl["result"]
        prog = await progress(c, s["user_id"], p)
        u = await user.get(c, s["user_id"])
        success = not res["is_suspended"]
        score = sum(res[k] for k in ("score_smile", "score_cute", "score_cool"))
        grade = 5 - sum(score >= snap["song"][k + "_rank_score"] for k in ("c", "b", "a", "s"))
        base = p["pt_base"][str(r["difficulty"])] * s["factor"]
        points = (
            (
                base * p["rank_percent"][res["battle_rank"] - 1] * p["score_percent"][grade - 1] * s["cheer_percent"]
                + 500000
            )
            // 1000000
            if success
            else (
                (p.get("pt_failed", {}).get(str(r["difficulty"]), 0) * s["factor"] * s["cheer_percent"] + 50) // 100
                if s["submission"] and (s["started_at"] is not None or json.loads(s["submission"]).get("is_abandoned"))
                else 0
            )
        )
        delta = p["test_rating_delta"][res["battle_rank"] - 1]
        if modern:
            if success:
                base, points = scoring.event_points(
                    modern, r["difficulty"], grade, res["battle_rank"], s["factor"], s["cheer_percent"]
                )
            delta = scoring.rating_delta(
                modern,
                r["difficulty"],
                own_entry_rating,
                entry_ratings,
                len(members),
                res["battle_rank"],
                submitted=s["submission"] is not None,
            )
        rating = max(0, prog["rating"] + delta)
        wire = (
            await basic_reward(c, u, s, snap, res)
            if success
            else dict(
                is_suspended=True,
                after_user_info=(await user.get_user_info(c, u)).model_dump(mode="json"),
                base_reward_info=dict(player_exp=0, game_coin=0, social_point=0),
                live_info=[dict(live_difficulty_id=snap["song"]["id"])],
                daily_reward_info=[],
                accomplished_achievement_list=[],
                added_achievement_list=[],
                new_achievement_cnt=0,
                unaccomplished_achievement_cnt=0,
            )
        )
        total = prog["points"] + points
        await ranking.metric(c, p, u.id, prog, dict(points=total, rating=rating))
        awards = []
        for milestone in p["point_rewards"]:
            if milestone["points"] > total:
                continue
            exists = (
                await sql(
                    c,
                    "SELECT 1 FROM sif006_award WHERE instance=:k AND user_id=:u AND threshold=:t",
                    k=p["instance"],
                    u=u.id,
                    t=milestone["points"],
                )
            ).scalar()
            if exists:
                continue
            for it in milestone["items"]:
                await reward.add_item(
                    c, u, await marathon.make_item(c, it), "スコアマッチ達成報酬", "Score Match milestone"
                )
            await sql(
                c,
                "INSERT INTO sif006_award VALUES(:k,:u,:t,:j)",
                k=p["instance"],
                u=u.id,
                t=milestone["points"],
                j=dump(milestone["items"]),
            )
            for item in await marathon.preview_items(c, milestone["items"]):
                # The native PT page animates each reward from its own threshold.
                item.update(required_event_point=milestone["points"], reward_box_flag=True)
                awards.append(item)
        await sql(
            c,
            "UPDATE sif006_progress SET points=:pt,rating=:rating,played=played+:played,updated_at=:t WHERE instance=:k AND user_id=:u",
            pt=total,
            rating=rating,
            t=now(),
            k=p["instance"],
            u=u.id,
            played=0 if late_user_id is not None else 1,
        )
        next_reward = next((v for v in p["point_rewards"] if v["points"] > total), None)
        rating_status = dict(rating=rating, evaluation=rating - prog["rating"], rating_rank=0)
        info = dict(
            event_id=p["event_id"],
            event_point_info=dict(
                before_event_point=prog["points"],
                after_event_point=total,
                before_total_event_point=prog["points"],
                after_total_event_point=total,
                base_event_point=(
                    base
                    if success
                    else (p.get("pt_failed", {}).get(str(r["difficulty"]), 0) * s["factor"] if points else 0)
                ),
                clear_event_point=points,
                added_event_point=points,
                event_point=points,
                event_yell_rate=s["cheer_percent"] / 100,
                score_rank_rate=(modern or p)["score_percent"][grade - 1] / 100 if success else 1,
                battle_rank_rate=(modern or p)["rank_percent"][res["battle_rank"] - 1] / 100 if success else 1,
                event_point_bonus_list=[],
            ),
            event_reward_info=awards,
            next_event_reward_info=(
                dict(event_point=next_reward["points"], rewards=await marathon.preview_items(c, next_reward["items"]))
                if next_reward
                else {}
            ),
        )
        wire.update(event_info=info, event_battle_rating_status=rating_status, server_timestamp=now())
        pr.update(result=res, event_battle_rating_status=rating_status, chat_id=s["chat_id"])
        if late_user_id is not None:
            old_index = next(
                i for i, old in enumerate(final) if old.get("user_info", {}).get("user_id") == late_user_id
            )
            final[old_index] = pr
        else:
            final.append(pr)
        await sql(
            c, "UPDATE sif006_seat SET receipt=:j WHERE room_id=:r AND user_id=:u", j=dump(wire), r=r["id"], u=u.id
        )
    await sql(c, "UPDATE sif006_room SET state='final',final_json=:j WHERE id=:r", j=dump(final), r=r["id"])
    await sql(c, "DELETE FROM sif006_active WHERE room_id=:r", r=r["id"])


async def end_room(c: idol.SchoolIdolUserParams, request: RoomRequest) -> Wire:
    await lock(c)
    r, s, snap = await owned(c, request)
    r = await advance(c, r)
    if r["state"] != "final":
        reject("room results not final")
    _, s, _ = await owned(c, request)
    await acknowledge_recovery(c, r["id"])
    return await receipt_wire(c, r, s, snap)


async def receipt_wire(c: Any, r: Any, s: Any, snap: Any) -> Wire:
    wire = json.loads(s["receipt"])
    # JSON null is a truthy userdata in the native client. Ordinary boxes
    # must omit the optional limited-event ID, including replayed receipts.
    for point in wire.get("effort_point", []):
        if point.get("limited_effort_event_id") is None:
            point.pop("limited_effort_event_id", None)
    if not wire.get("is_suspended") and "effort_point" in wire:
        # Restore the native display flag on older receipts without granting again.
        wire.setdefault("is_effort_point_visible", True)
    if wire.get("is_suspended") and "after_user_info" not in wire:
        # Older failed receipts predate the native cache-observer contract.
        # Enrich only the response; do not rewrite or credit the saved receipt.
        u = await user.get(c, c.token.user_id)
        wire["after_user_info"] = (await user.get_user_info(c, u)).model_dump(mode="json")
    # After revealing first place, the native result room starts its timer.
    # Zero selects the client's normal result-view duration, not the live deadline.
    wire.update(
        matching_user=json.loads(r["final_json"]),
        battle_player_num=4,
        end_wait_time=0,
        polling_interval=snap["rules"]["poll_seconds"],
    )
    return Wire(wire)


async def top(c: idol.SchoolIdolUserParams, request: EventRequest) -> Wire:
    await lock(c)
    p = event(request.event_id)
    await sweep(c)
    prog = await progress(c, c.token.user_id, p)
    percent, slots = await cheer(c, c.token.user_id, p)
    rewards = [
        dict(point_count=x["points"], reward_list=await marathon.preview_items(c, x["items"]))
        for x in p["point_rewards"]
    ]
    result = dict(
        event_id=p["event_id"],
        event_status=dict(total_event_point=prog["points"], event_point=prog["points"], event_rank=0),
        event_battle_rating_status=dict(rating=prog["rating"], evaluation=0, rating_rank=0),
        event_yell_unit_list=[dict(x, cheer_type=1) for x in p["cheer_units"]],
        event_yell_unit_deck_detail=slots,
        event_yell_percent=percent,
        event_reward_info=dict(event_point=rewards, event_ranking=[], live_ranking=[]),
        notice_list=[],
        event_scenario=dict(progress=0, event_scenario_status=[]),
        test_configuration=True,
    )
    return Wire(await ranking.decorate_top(c, p, result))


async def battle_info(c: idol.SchoolIdolUserParams) -> ListWire:
    instances = schedule.current().instances(schedule.EventType.SCORE_MATCH)
    visible = [instance for instance in instances if instance.phase(now()) != schedule.EventPhase.HIDDEN]
    if not visible:
        return ListWire([])
    await lock(c)
    rows = []
    for instance in visible:
        policy = instance.rules
        pr = await progress(c, c.token.user_id, policy)
        effective = await play_policy(c, policy)
        rows.append(
            dict(
                event_id=policy["event_id"],
                event_point=pr["points"],
                total_event_point=pr["points"],
                event_battle_difficulty_m=[
                    dict(difficulty=d, capital_type=1, capital_value=effective["lp"][str(d)])
                    for d in sorted(int(value) for value in effective["lp"])
                ],
                event_battle_rating_status=dict(rating=pr["rating"], evaluation=0, rating_rank=0),
                event_scenario=dict(progress=0, event_scenario_status=[]),
            )
        )
    return ListWire(rows)

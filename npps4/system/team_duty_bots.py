"""Local cooperative NPC approximation, frozen before play; not an official CPU algorithm."""

import json
import random
import secrets
import statistics

import sqlalchemy

from . import team_duty_rules as rules
from ..db import team_duty as db

from typing import Any

# Rank-up icons are embedded in both 0.5.0 clients (the initial-UR resource pool).
AVATARS = (330, 367, 378, 703, 1131, 1298, 1308, 1372, 1743, 1789, 1813, 1912, 1997, 2085, 2158, 2200, 2236, 2310)
NAMES = (
    "认真的同学",
    "开朗的同学",
    "温柔的同学",
    "充满期待的同学",
    "热爱音乐的同学",
    "元气满满的同学",
    "努力练习的同学",
    "喜欢跳舞的同学",
    "爱唱歌的同学",
    "乐于助人的同学",
    "追逐梦想的同学",
    "笑容灿烂的同学",
)


def generate(song: rules.Song, humans: list[dict], positions: list[int], *, seed: int) -> dict[int, dict]:
    """Use comparable human decks, with bounded variation, once per missing seat.

    Recent scores from the exact same deck/attribute/difficulty calibrate skills.
    Without those, use the selected deck's effective attribute and microphones as
    a conservative estimate. Neither path reads the current song's submitted score.
    """
    if not positions:
        return {}
    if not humans:
        raise ValueError("NPC generation needs a prepared human deck")
    rng = random.Random(seed)
    average_mics = round(statistics.mean(h["microphones"] for h in humans))
    available_mics = list(range(max(1, average_mics - 2), min(10, average_mics + 2) + 1))
    mics = rng.sample(available_mics, len(positions))
    avatars = rng.sample(AVATARS, len(positions))
    names = rng.sample(NAMES, len(positions))
    total_mics = sum(h["microphones"] for h in humans) + sum(mics)
    strength = statistics.mean(h["score_per_note"] for h in humans)
    average_level = round(statistics.mean(h["level"] for h in humans))
    result = {}
    for index, position in enumerate(positions):
        perfect_rate = rng.randint(8800, 9800)
        perfect = song.notes * perfect_rate // 10000
        # Some NPCs FC, others break combo; totals always match the chart.
        breaks = 0 if rng.random() < 0.3 else max(1, song.notes * rng.randint(2, 12) // 1000)
        breaks = min(breaks, song.notes - perfect)
        great = song.notes - perfect - breaks
        break_positions = sorted(rng.sample(range(song.notes), breaks))
        boundaries = [-1, *break_positions, song.notes]
        combo = max(b - a - 1 for a, b in zip(boundaries, boundaries[1:]))
        score = round(strength * song.notes * (100 + total_mics) / 100 * rng.uniform(0.85, 1.15))
        submission = rules.Submission(
            score=max(1, min(100000000, score)),
            perfect=perfect,
            great=great,
            good=breaks,
            bad=0,
            miss=0,
            max_combo=combo,
            failed=False,
        )
        submission.check_chart(song)
        avatar = avatars[index]
        result[position] = dict(
            generator="deck-relative-v1",
            microphones=mics[index],
            bot_result=submission.model_dump(),
            bot_profile=dict(
                is_npc=True,
                setting_award_id=1,
                npc_info=dict(
                    npc_id=-position, name=names[index], level=max(1, min(1000, average_level + rng.randint(-20, 20)))
                ),
                center_unit_info=dict(
                    unit_id=avatar,
                    level=100,
                    rank=2,
                    display_rank=2,
                    is_rank_max=True,
                    is_love_max=True,
                    is_level_max=True,
                    is_signed=False,
                ),
                event_battle_rating_status=dict(rating=0, evaluation=0, rating_rank=0),
            ),
        )
    return result


async def sample(c: Any, assets: dict, snapshot: dict, ready: list[dict], positions: list[int]) -> dict[int, dict]:
    song = rules.Song.model_validate_json(rules.dump(snapshot["song"]))
    asset = assets[str(song.live_difficulty_id)]["song"]
    attribute = int(asset["attribute_icon_id"])
    field = {1: "total_smile", 2: "total_cute", 3: "total_cool"}[attribute]
    humans = []
    for seat in ready:
        packed_deck = json.loads(seat["deck"])
        payloads = dict(
            (
                await c.db.main.execute(
                    sqlalchemy.select(db.payload.c.kind, db.payload.c.data).where(
                        db.payload.c.room_id == seat["room_id"],
                        db.payload.c.user_id == seat["user_id"],
                        db.payload.c.kind.in_(("deck", "profile")),
                    )
                )
            ).all()
        )
        frozen = json.loads(payloads.get("deck", "{}"))
        profile = json.loads(payloads.get("profile", "{}"))
        mics = packed_deck["microphones"]
        effective_attribute = frozen.get("stats", {}).get(field, 0)
        # Local estimate only: base tap score, combo growth, and skill-strength proxy.
        estimated = max(1, effective_attribute * 0.0132 * (1 + mics * 0.10))
        if not effective_attribute:
            estimated = max(1, song.score_target / 4 / song.notes)
        previous = (
            (
                await c.db.main.execute(
                    sqlalchemy.select(db.room.c.snapshot, db.seat.c.deck, db.seat.c.submission)
                    .join(db.seat, db.seat.c.room_id == db.room.c.id)
                    .where(
                        db.seat.c.user_id == seat["user_id"],
                        db.room.c.state == "settled",
                        db.room.c.difficulty == song.difficulty,
                        db.seat.c.submission.is_not(None),
                    )
                    .order_by(db.room.c.id.desc())
                    .limit(20)
                )
            )
            .mappings()
            .all()
        )
        comparable = []
        for row in previous:
            prior_deck = json.loads(row["deck"] or "{}")
            if prior_deck.get("snapshot_hash") != packed_deck.get("snapshot_hash"):
                continue
            prior = json.loads(row["snapshot"])
            prior_asset = assets.get(str(prior["song"]["live_difficulty_id"]), {}).get("song", {})
            submission = json.loads(row["submission"])
            if prior_asset.get("attribute_icon_id") != attribute or submission["failed"] or submission["score"] <= 0:
                continue
            support = (prior.get("support") or {}).get("score_percent", 0)
            comparable.append(submission["score"] / prior["song"]["notes"] / (1 + support / 100))
            if len(comparable) == 5:
                break
        humans.append(
            dict(
                microphones=mics,
                score_per_note=statistics.median(comparable) if comparable else estimated,
                level=profile.get("user_info", {}).get("level", 1),
            )
        )
    return generate(song, humans, positions, seed=secrets.randbits(128))

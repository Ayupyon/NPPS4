"""Versioned SM scoring, using the user-selected 2017/2022 community research.

Room snapshots own all sampled NPC values and entry ratings. Never re-sample on
poll/retry or use a previously updated participant's rating for a peer's result.
"""

import bisect
import hashlib
import json
import math
import random
import secrets

from typing import Any


def truncate_div(numerator: int, denominator: int) -> int:
    return (1 if numerator >= 0 else -1) * (abs(numerator) // denominator)


def round_div(numerator: int, denominator: int) -> int:
    """Nearest integer, half away from zero; no binary floating-point tie errors."""
    return (1 if numerator >= 0 else -1) * ((abs(numerator) * 2 + denominator) // (2 * denominator))


def rating_delta(
    rules: dict[str, Any],
    difficulty: int,
    own: int,
    ratings: list[int],
    humans: int,
    rank: int,
    *,
    submitted: bool = True,
) -> int:
    if not submitted:
        return 0
    if len(ratings) != 4 or not 1 <= humans <= 4 or not 1 <= rank <= 4:
        raise ValueError("Score Match requires four seats and one to four human players")
    if difficulty in (1, 2, 3) and rules["low_difficulty_mode"] == "legacy":
        return rules["low_difficulty_delta"][rank - 1]
    index = bisect.bisect_right(rules["rating_thresholds"], own)
    base = rules["rating_bases"][index][rank - 1]
    correction = truncate_div(sum(ratings) - 4 * own, 160)
    change = round_div((base + correction) * humans, 4)
    return max(3, change) if rank == 1 else change


def event_points(
    rules: dict[str, Any],
    difficulty: int,
    grade: int,
    rank: int,
    factor: int,
    cheer_percent: int,
) -> tuple[int, int]:
    base = rules["pt_base"][str(difficulty)] * factor
    value = base * rules["score_percent"][grade - 1] * rules["rank_percent"][rank - 1] * cheer_percent
    return base, round_div(value, 1000000)


def sample_npcs(
    rules: dict[str, Any], host_rating: int, rng: Any = None, *, note_count: int | None = None
) -> list[dict[str, Any]]:
    rng = rng or secrets.SystemRandom()
    result = []
    for _ in range(4):
        ur = rng.random() < rules["npc"]["ur_probability"]
        tier = "ur" if ur else "ssr"
        mean, sigma = rules["npc"][tier + "_rating_normal"]
        ratio = max(0.0, rng.gauss(mean, sigma))
        rating = max(0, math.floor(host_rating * ratio + 0.5))
        if ur:
            mean, sigma = rules["npc"]["ur_score_normal"]
            score_ratio = rng.gauss(mean, sigma)
        else:
            mean, sigma = rules["npc"]["ssr_score_noise_normal"]
            # At zero SMpt, use the sampled ratio instead of dividing by zero.
            actual_ratio = rating / host_rating if host_rating else ratio
            score_ratio = rules["npc"]["ssr_rating_score_slope"] * actual_ratio + rng.gauss(mean, sigma)
        result.append(
            dict(
                rating=rating,
                score_ratio=max(0.0, score_ratio),
                rarity=4 if ur else 5,
                unit_id=rng.choice(rules["npc"][tier + "_unit_ids"]),
            )
        )
    if note_count is not None:
        for npc in result:
            npc["max_combo"] = simulate_combo(note_count, npc["rarity"], rng)
            npc["combo_model"] = "local-longest-streak-v1"
    return result


def simulate_combo(note_count: int, rarity: int, rng: Any) -> int:
    """Local display simulation, not a claimed official NPC formula.

    Freeze the longest unbroken run at room creation. It has no effect on the
    article's host-relative NPC score, placement, event PT or rating formulas.
    """
    longest = streak = 0
    for _ in range(note_count):
        streak = 0 if rng.random() < (0.002 if rarity == 4 else 0.006) else streak + 1
        longest = max(longest, streak)
    return longest


def npc_combo(snapshot: dict[str, Any], position: int) -> int:
    npc = snapshot["npc"][position - 1]
    count = len(snapshot["chart"]["notes_list"])
    if "max_combo" in npc:
        return max(0, min(count, npc["max_combo"]))
    # Pre-fix rooms have no combo sample. Derive a stable display-only fallback;
    # polling, retries and late submissions must never re-roll the same NPC.
    seed = hashlib.sha256(json.dumps([snapshot, position], sort_keys=True).encode()).digest()
    return simulate_combo(count, npc.get("rarity", 5), random.Random(seed))


def result_players(snapshot: dict[str, Any], members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Competition ranks: 1111, 1224, 1233; failures/non-submitters always fourth."""
    empty = dict(score_smile=0, score_cute=0, score_cool=0, max_combo=0, is_suspended=True, is_full_combo=False)
    players = []
    for seat in members:
        value = json.loads(seat["submission"]) if seat["submission"] else dict(empty)
        value["is_full_combo"] = not value["is_suspended"] and value["max_combo"] == len(
            snapshot["chart"]["notes_list"]
        )
        players.append(dict(position=seat["position"], user_id=seat["user_id"], result=value))
    host = next(p for p in players if p["position"] == 1)
    host_score = sum(host["result"][k] for k in ("score_smile", "score_cute", "score_cool"))
    if host["result"]["is_suspended"]:
        # A failed host may report zero or an incomplete score. NPCs still
        # finish the song, so use at least the frozen S-rank chart baseline.
        # This is a local failure fallback, not an official NPC formula.
        # Old unfinished rooms derive the same baseline from their frozen song.
        baseline = snapshot.get("npc_failure_score_base", snapshot.get("song", {}).get("s_rank_score", 1))
        host_score = max(host_score, baseline)
    for i in range(len(players), 4):
        npc = snapshot["npc"][i]
        score = max(0, math.floor(host_score * npc["score_ratio"] + 0.5))
        combo = npc_combo(snapshot, i + 1) if score else 0
        players.append(
            dict(
                position=i + 1,
                user_id=None,
                result=dict(
                    score_smile=score,
                    score_cute=0,
                    score_cool=0,
                    max_combo=combo,
                    is_suspended=False,
                    is_full_combo=combo > 0 and combo == len(snapshot["chart"]["notes_list"]),
                ),
            )
        )

    def eligible(player: dict[str, Any]) -> bool:
        return not player["result"]["is_suspended"] and not player["result"].get("is_late", False)

    def score(player: dict[str, Any]) -> int:
        return sum(player["result"][k] for k in ("score_smile", "score_cute", "score_cool"))

    for player in players:
        player["result"]["battle_rank"] = (
            1 + sum(eligible(other) and score(other) > score(player) for other in players) if eligible(player) else 4
        )
    return sorted(players, key=lambda p: (p["result"]["battle_rank"], p["position"]))

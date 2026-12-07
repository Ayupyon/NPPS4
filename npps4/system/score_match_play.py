"""Versioned SM song pools and modern (alternating-hand) EXPERT random charts.

Altered Python implementation of the non-swing rules documented by
MilesElectric168 / MikuAuahDark in livesim2_async/game/live/randomizer3.lua.
See docs/score-match-randomizer-license.txt for the original license.
The PRNG is Python's seeded Random, not the original game's unknown PRNG.
"""

import copy
import hashlib
import itertools
import json
import math
import random
import secrets

from typing import Any

VERSION = "sm-new-random-v2"
RELEASE_GUARD_US = 20_000
ALL = tuple(range(1, 10))
SIDES = (1, 2, 3, 4, 6, 7, 8, 9)
HAND_LANES = (SIDES[:4], SIDES[4:])


def opposite(position: int) -> tuple[int, ...]:
    return (6, 7, 8, 9) if position < 5 else (1, 2, 3, 4) if position > 5 else SIDES


def policy(base: dict[str, Any], options: dict[str, Any], technical: bool) -> dict[str, Any]:
    """Derive new-room rules without rewriting the registered event/reward policy."""
    out = copy.deepcopy(base)
    if options["song_pool_mode"] not in ("merged", "phased"):
        raise ValueError("unknown Score Match song pool mode")
    out["play_revision"] = options["revision"]
    out["song_pool_mode"] = options["song_pool_mode"]
    if technical and options["technical_enabled"]:
        # Stable aliases work for later events too; clients receive the cast row
        # in matching.live_info, so no per-event client database rewrite is needed.
        fixed = [s for s in out["songs"] if s["difficulty"] == 5 and s.get("technical_fixed")]
        if any(
            s.get("random_flag", 0)
            or s.get("random_algorithm")
            or s.get("swing_flag", 0)
            or s.get("lane_count", 9) != 9
            for s in fixed
        ):
            raise ValueError("fixed TECHNICAL requires nine-lane non-swing charts without randomization")
        normal = [s for s in out["songs"] if s["difficulty"] != 5]
        fixed_ids = {s["id"] for s in fixed}
        if len(fixed_ids) != len(fixed) or fixed_ids.intersection(s["id"] for s in normal):
            raise ValueError("fixed TECHNICAL charts require unique IDs")
        out["songs"] = normal + fixed
        existing = {s["id"] for s in out["songs"]}
        seen = set()
        for song in base["songs"]:
            if song["difficulty"] == 4:
                if song["live_setting_id"] in seen:
                    continue
                seen.add(song["live_setting_id"])
                alias = 990000 + song["live_setting_id"]
                if alias in existing or song.get("swing_flag", 0) or song.get("lane_count", 9) != 9:
                    raise ValueError("TECHNICAL requires unique aliases and nine-lane non-swing EXPERT charts")
                existing.add(alias)
                out["songs"].append(dict(song, id=alias, difficulty=5, random_flag=1, random_algorithm=VERSION))
        for field in ("lp", "pt_base", "pt_failed"):
            out[field]["5"] = out[field]["4"]
    else:
        out["songs"] = [s for s in out["songs"] if s["difficulty"] != 5]
        for field in ("lp", "pt_base", "pt_failed"):
            out[field].pop("5", None)
    return out


def apply_technical_metadata(rules: dict[str, Any], metadata: dict[tuple[int, str], tuple[int, int]]) -> None:
    """Keep a random chart's native star rating and stage background together."""
    for song in rules["songs"]:
        if song["difficulty"] != 5 or not song.get("random_algorithm"):
            continue
        native = metadata.get((song["live_track_id"], song["notes_setting_asset"]))
        if native is not None:
            song["stage_level"], song["asset_background_id"] = native


def pool(policy: dict[str, Any], difficulty: int, at: int) -> list[dict[str, Any]]:
    merged = policy["song_pool_mode"] == "merged"
    phase = int(at >= policy["phase2"])
    # Repeated rows in two historical phases must not double a song's weight.
    selected = {}
    for song in policy["songs"]:
        if song["difficulty"] == difficulty and (merged or song.get("phase", 0) <= phase):
            selected.setdefault((song["live_setting_id"], song.get("random_flag", 0)), song)
    return list(selected.values())


def rotation_draw(
    songs: list[dict[str, Any]], previous: dict[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Draw without replacement; the new room atomically persists the remaining bag.

    The caller holds the matching transaction lock and supplies the latest room
    hosted by this user in this event/difficulty. Changes to the actual pool
    start a fresh cycle; joining someone else's room never calls this function.
    """
    by_id = {song["id"]: song for song in songs}
    if not songs or len(by_id) != len(songs):
        raise ValueError("rotation requires a nonempty pool with unique chart IDs")
    identity = sorted((s["id"], s["live_setting_id"], s.get("random_flag", 0)) for s in songs)
    fingerprint = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    previous = previous or {}
    state = previous.get("song_rotation", {})
    continuing = state.get("version") == 1 and state.get("pool_hash") == fingerprint
    remaining = list(state["remaining"]) if continuing else list(by_id)
    cycle = state["cycle"] if continuing else 1
    if continuing and (len(set(remaining)) != len(remaining) or not set(remaining).issubset(by_id)):
        raise ValueError("invalid persisted song rotation")
    if not remaining:
        remaining = list(by_id)
        cycle += 1
    candidates = remaining
    last = previous.get("song", {}).get("id")
    if len(remaining) == len(by_id) and len(remaining) > 1 and last in remaining:
        candidates = [song_id for song_id in remaining if song_id != last]
    chosen = secrets.choice(candidates)
    remaining.remove(chosen)
    return copy.deepcopy(by_id[chosen]), dict(version=1, pool_hash=fingerprint, cycle=cycle, remaining=remaining)


def randomize(notes: list[dict[str, Any]], seed: int, version: str = VERSION) -> list[dict[str, Any]]:
    """Generate room positions reproducibly without modifying the source notes."""
    rng = random.Random(seed)
    result = copy.deepcopy(notes)
    if any(n["effect"] not in (1, 2, 3, 4) or not 1 <= n["position"] <= 9 for n in result):
        raise ValueError("unsupported TECHNICAL note type or lane")
    if any(a["timing_sec"] > b["timing_sec"] for a, b in zip(result, result[1:])):
        raise ValueError("TECHNICAL notes must be time ordered")
    if version == VERSION:
        return _randomize_v2(result, rng)
    if version == "sm-new-random-v1":
        return _randomize_v1(result, rng)
    raise ValueError(f"unknown TECHNICAL randomizer {version}")


def _start_us(note: dict[str, Any]) -> int:
    # Clients quantize heads to milliseconds but retain fractional hold durations.
    return math.floor(note["timing_sec"] * 1000) * 1000


def _randomize_v2(result: list[dict[str, Any]], rng: random.Random) -> list[dict[str, Any]]:
    release = [-RELEASE_GUARD_US - 1] * 2
    hold_lane = [0, 0]
    previous_time = -201_000
    previous_lane = 5
    previous_double_action = False
    for start, heads in itertools.groupby(result, key=_start_us):
        group = list(heads)
        free = [hand for hand in (0, 1) if release[hand] <= start]
        if len(group) > len(free):
            raise ValueError(f"TECHNICAL chart requires more than two hands at {start // 1000} ms")
        rested = [hand for hand in free if start - release[hand] > RELEASE_GUARD_US]
        double_action = len(group) == 2 or any(start - end < 1000 for end in release)
        if len(group) == 1 and len(rested) == 2:
            # With both hands unrestricted a sparse, ordinary tap may use center.
            candidates = SIDES if group[0]["effect"] == 3 else ALL
            if not previous_double_action and start - previous_time < 201_000:
                candidates = opposite(previous_lane)
            group[0]["position"] = rng.choice(candidates)
        else:
            if len(group) == 2:
                first = rng.randrange(2)
                hands = (first, 1 - first)
            else:
                hands = (rng.choice(rested or free),)
            for note, hand in zip(group, hands):
                lanes = HAND_LANES[hand]
                if hand not in rested:
                    # A double or an occupied opposite hand can force immediate reuse.
                    lanes = tuple(lane for lane in lanes if lane != hold_lane[hand])
                note["position"] = rng.choice(lanes)
        for note in group:
            if note["effect"] == 3:
                position = note["position"]
                hand = int(position > 5)
                release[hand] = start + round(note["effect_value"] * 1_000_000)
                hold_lane[hand] = position
        previous_time, previous_lane = start, group[-1]["position"]
        previous_double_action = double_action
    return result


def _randomize_v1(result: list[dict[str, Any]], rng: random.Random) -> list[dict[str, Any]]:
    """Reproduce the exact draws and floating-point timing used in v1 snapshots."""
    recent_time = release_time = 0.0
    recent_position = hold_position = 0
    double_action = False
    for i, note in enumerate(result):
        t = note["timing_sec"]
        hold = note["effect"] == 3
        simultaneous = (i > 0 and result[i - 1]["timing_sec"] == t) or (
            i + 1 < len(result) and result[i + 1]["timing_sec"] == t
        )
        if i == 0:
            candidates = SIDES if hold or simultaneous else ALL
        elif simultaneous:
            candidates = opposite(result[i - 1]["position"]) if t - result[i - 1]["timing_sec"] < 0.001 else SIDES
        elif t - release_time < 0.0025:
            candidates = opposite(hold_position)
        elif double_action:
            candidates = SIDES if hold else ALL
        elif t - recent_time < 0.201:
            candidates = opposite(recent_position)
        else:
            candidates = SIDES if hold else ALL
        note["position"] = rng.choice(candidates)
        if i:
            double_action = (
                t - recent_time < 0.001 or t - release_time < 0.001 or t + note["effect_value"] - release_time < 0.001
            )
            if t > release_time:
                release_time = 0.0
                hold_position = 0
        if hold and t + note["effect_value"] > release_time:
            hold_position = note["position"]
            release_time = t + note["effect_value"]
        recent_time, recent_position = t, note["position"]
    return result

"""Versioned SM song pools and compatibility exports for existing rooms."""

import copy
import hashlib
import json
import secrets

from . import random_chart

from typing import Any

VERSION = random_chart.VERSION
randomize = random_chart.randomize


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

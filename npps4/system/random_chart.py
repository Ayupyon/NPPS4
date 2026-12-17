"""Seeded chart generation shared by catalog validation and gameplay.

Altered Python implementation of the non-swing rules documented by
MilesElectric168 / MikuAuahDark in livesim2_async/game/live/randomizer3.lua.
See docs/score-match-randomizer-license.txt for the original license.
The PRNG is Python's seeded Random, not the original game's unknown PRNG.
"""

import copy
import enum
import itertools
import math
import random

import pydantic

from typing import Any


class Algorithm(enum.StrEnum):
    V2 = "sm-new-random-v2"


VERSION = Algorithm.V2.value
RELEASE_GUARD_US = 20_000
ALL = tuple(range(1, 10))
SIDES = (1, 2, 3, 4, 6, 7, 8, 9)
HAND_LANES = (SIDES[:4], SIDES[4:])


def opposite(position: int) -> tuple[int, ...]:
    return (6, 7, 8, 9) if position < 5 else (1, 2, 3, 4) if position > 5 else SIDES


def randomize(notes: list[dict[str, Any]], seed: int, version: str = VERSION) -> list[dict[str, Any]]:
    """Generate room positions reproducibly without modifying the source notes."""
    rng = random.Random(seed)
    result = copy.deepcopy(notes)
    if any(n["effect"] not in (1, 2, 3, 4) or not 1 <= n["position"] <= 9 for n in result):
        raise ValueError("unsupported TECHNICAL note type or lane")
    if any(a["timing_sec"] > b["timing_sec"] for a, b in zip(result, result[1:])):
        raise ValueError("TECHNICAL notes must be time ordered")
    generator = GENERATORS.get(version)
    if generator is None:
        raise ValueError(f"unknown TECHNICAL randomizer {version}")
    return generator(result, rng)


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


GENERATORS = {VERSION: _randomize_v2, "sm-new-random-v1": _randomize_v1}


class Configuration(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")
    enabled: pydantic.StrictBool
    stage_level: pydantic.StrictInt = pydantic.Field(ge=1, le=12)
    algorithm: Algorithm

    @property
    def background_id(self) -> int:
        return {11: 32, 12: 125}.get(self.stage_level, self.stage_level)

    def resolve(self, source: dict[str, Any], *, source_available: bool) -> dict[str, Any] | None:
        if not self.enabled or not source_available or source["difficulty"] == 5:
            return None
        return dict(
            source,
            stage_level=self.stage_level,
            asset_background_id=self.background_id,
            random_flag=1,
            random_algorithm=self.algorithm.value,
        )


def compatibility_error(notes: list[dict[str, Any]], algorithm: Algorithm = Algorithm.V2) -> str | None:
    if not notes:
        return "Random charts require a nonempty beatmap"
    try:
        # Hand occupancy depends on timing and duration, irrespective of lane draws.
        randomize(notes, 0, algorithm.value)
    except (ValueError, OverflowError) as error:
        return str(error)
    return None

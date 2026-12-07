"""Validated, explicit rules for the isolated native cooperative-event implementation.

Point bases, mission targets and microphone calculation are not inferred from SM.
The integration layer must supply server-verified decks and event-specific values.
"""

import hashlib
import json

import pydantic

from typing import Literal, Self


class Model(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", frozen=True, strict=True)


class Song(Model):
    live_difficulty_id: int = pydantic.Field(gt=0)
    live_setting_id: int = pydantic.Field(gt=0)
    difficulty: Literal[1, 2, 3, 4, 6]
    notes: int = pydantic.Field(gt=0, le=10000)
    duration: int = pydantic.Field(gt=0, le=1800)
    lp: int = pydantic.Field(gt=0, le=100)
    base_points: int = pydantic.Field(ge=0, le=100000)
    score_target: int = pydantic.Field(gt=0, le=400000000)
    perfect_target: int = pydantic.Field(gt=0, le=40000)
    score_thresholds: tuple[int, int, int, int] | None = None
    combo_thresholds: tuple[int, int, int, int] | None = None

    @pydantic.model_validator(mode="after")
    def possible_target(self) -> Self:
        if self.perfect_target > 4 * self.notes:
            raise ValueError("PERFECT target exceeds the four-player note count")
        for values in (self.score_thresholds, self.combo_thresholds):
            if values is not None and (min(values) <= 0 or tuple(sorted(values)) != values):
                raise ValueError("rank thresholds must be positive and ascending (C/B/A/S)")
        if self.combo_thresholds is not None and self.combo_thresholds[-1] > self.notes:
            raise ValueError("combo threshold exceeds chart notes")
        return self


class Rules(Model):
    instance: str = pydantic.Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    event_id: int = pydantic.Field(gt=0)
    start: int = pydantic.Field(ge=0)
    end: int = pydantic.Field(gt=0)
    public_wait: int = pydantic.Field(default=30, ge=5, le=300)
    private_wait: int = pydantic.Field(default=300, ge=10, le=3600)
    countdown: int = pydantic.Field(default=5, ge=1, le=30)
    result_grace: int = pydantic.Field(default=60, ge=5, le=600)
    finish_grace: int = pydantic.Field(default=420, ge=5, le=3600)
    songs: tuple[Song, ...] = pydantic.Field(min_length=1)
    mission_types: tuple[Literal["score", "perfect"], ...] = ("score", "perfect")
    contribution_rates: tuple[int, int, int, int]
    failure_points: int = pydantic.Field(ge=0, le=100000)
    bot_score: int = pydantic.Field(ge=0, le=100000000)
    bot_perfect_percent: int = pydantic.Field(ge=0, le=100)
    bot_microphones: int = pydantic.Field(ge=1, le=10)
    point_formula: Literal["legacy", "tables-v1"] = "legacy"
    mission_drop_table: Literal["none", "eis-20201014-v1"] = "none"

    @pydantic.model_validator(mode="after")
    def consistent(self) -> Self:
        if self.start >= self.end:
            raise ValueError("event start must precede end")
        if not self.mission_types or len(set(self.mission_types)) != len(self.mission_types):
            raise ValueError("mission types must be nonempty and unique")
        if len({s.live_difficulty_id for s in self.songs}) != len(self.songs):
            raise ValueError("duplicate event chart ID")
        if any(r < 0 or r > 1000 for r in self.contribution_rates):
            raise ValueError("contribution rate out of range")
        if tuple(sorted(self.contribution_rates, reverse=True)) != self.contribution_rates:
            raise ValueError("contribution rates must be descending")
        if self.point_formula == "tables-v1" and any(
            s.score_thresholds is None or s.combo_thresholds is None for s in self.songs
        ):
            raise ValueError("table PT formula requires chart-specific score and combo thresholds")
        return self

    def digest(self) -> str:
        return hashlib.sha256(dump(self.model_dump(mode="json")).encode()).hexdigest()


class PreparedDeck(Model):
    """Trusted adapter output, never accepted directly from a client request."""

    deck_id: int = pydantic.Field(ge=1, le=100)
    microphones: int = pydantic.Field(ge=1, le=10)
    snapshot_hash: str = pydantic.Field(pattern=r"^[0-9a-f]{64}$")


class Submission(Model):
    score: int = pydantic.Field(ge=0, le=100000000)
    perfect: int = pydantic.Field(ge=0, le=10000)
    great: int = pydantic.Field(ge=0, le=10000)
    good: int = pydantic.Field(ge=0, le=10000)
    bad: int = pydantic.Field(ge=0, le=10000)
    miss: int = pydantic.Field(ge=0, le=10000)
    max_combo: int = pydantic.Field(ge=0, le=10000)
    failed: bool = False

    def check_chart(self, song: Song) -> None:
        judged = self.perfect + self.great + self.good + self.bad + self.miss
        if judged > song.notes or (not self.failed and judged != song.notes):
            raise ValueError("judgement count does not match chart")
        if self.max_combo > self.perfect + self.great:
            raise ValueError("combo exceeds successful judgements")


def dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def mission_rank(value: int, target: int) -> tuple[str, int, int]:
    """Native thresholds, floored as in Mission.getSpecifiedRankGoalValue."""
    if value < 0 or target <= 0:
        raise ValueError("invalid mission progress")
    for name, native_id, threshold, rate in (
        ("SSS", 7, 150, 145),
        ("SS", 6, 120, 135),
        ("S", 1, 100, 125),
        ("A", 2, 70, 115),
        ("B", 3, 50, 110),
        ("C", 4, 30, 105),
        ("D", 5, 0, 100),
    ):
        if value >= target * threshold // 100:
            return name, native_id, rate
    raise AssertionError("unreachable")


def contribution_ranks(values: list[int]) -> list[int]:
    """Competition ranking: tied first places are followed by third place."""
    return [1 + sum(other > value for other in values) for value in values]


def point_breakdown(
    policy: Rules, song: Song, result: dict, factor: int, rank: int, mission_rate: int, *, cheer_percent: int = 100
) -> dict:
    """Freeze the displayed factors with the receipt; round down only once at the end.

    Legacy rooms retain their original formula. Failure is deliberately separate
    from the supplied success table and retains its configured base times LP.
    """
    if factor not in (1, 2, 3, 4) or rank not in (1, 2, 3, 4):
        raise ValueError("invalid LP factor or contribution rank")
    if type(cheer_percent) is not int or not 100 <= cheer_percent <= 600:
        raise ValueError("invalid cheer percent")
    base = (policy.failure_points if result["failed"] else song.base_points) * factor
    score_rate = combo_rate = team_rate = task_rate = 100
    if not result["failed"]:
        team_rate = policy.contribution_rates[rank - 1]
        task_rate = mission_rate
        if policy.point_formula == "tables-v1":
            score_rate = (100, 105, 110, 115, 120)[sum(result["score"] >= n for n in song.score_thresholds)]
            combo_rate = (100, 102, 104, 106, 108)[sum(result["max_combo"] >= n for n in song.combo_thresholds)]
    points = base * score_rate * combo_rate * team_rate * task_rate * cheer_percent // 100**5
    return dict(
        base=base,
        score=score_rate,
        combo=combo_rate,
        team=team_rate,
        mission=task_rate,
        cheer=cheer_percent,
        points=points,
    )

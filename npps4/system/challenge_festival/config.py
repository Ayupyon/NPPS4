"""Explicit, versioned CF rules. Incomplete historical data cannot silently enable an event."""

import hashlib
import json
import pathlib

import pydantic

from ..medley import config as shared


def digest(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


class Model(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True, extra="forbid")


class Song(shared.Song):
    random_flag: bool = False
    asset_background_id: int = pydantic.Field(ge=1)


class Course(Model):
    course_id: int = pydantic.Field(ge=1, le=6)
    lp: int = pydantic.Field(gt=0)
    base_pt: list[int] = pydantic.Field(min_length=5, max_length=5)
    exp: list[int] = pydantic.Field(min_length=5, max_length=5)
    coin: list[int] = pydantic.Field(min_length=5, max_length=5)
    bond: list[int] = pydantic.Field(min_length=5, max_length=5)
    rounds: list[list[Song]] = pydantic.Field(min_length=5, max_length=5)
    guest_rate: list[int] = pydantic.Field(min_length=5, max_length=5)
    # Each round has its own drop weights, including the purchased rarity boost.
    drops: list[list[shared.Drop]] = pydantic.Field(min_length=5, max_length=5)
    boosted_drops: list[list[shared.Drop]] = pydantic.Field(min_length=5, max_length=5)

    @pydantic.model_validator(mode="after")
    def check(self):
        if any(v < 0 for values in (self.base_pt, self.exp, self.coin, self.bond) for v in values):
            raise ValueError("negative course reward")
        if any(not 0 <= v <= 10000 for v in self.guest_rate):
            raise ValueError("guest probability must use basis points")
        for songs in self.rounds:
            if not songs or len({s.live_difficulty_id for s in songs}) != len(songs):
                raise ValueError("round needs a nonempty, unique chart pool")
            if any(not s.score_limits or not s.combo_limits for s in songs):
                raise ValueError("actual client chart rank thresholds are required")
        for pool in self.drops + self.boosted_drops:
            if not pool or {d.grade for d in pool} != {"bronze", "silver", "gold"}:
                raise ValueError("each round needs bronze, silver and gold drop data")
        return self


class Guest(Model):
    unit_id: int = pydantic.Field(gt=0)
    member: int = pydantic.Field(ge=1, le=9)
    costume: str
    year: int = pydantic.Field(ge=1, le=3)
    group: str
    effect: str = pydantic.Field(pattern="^(pt|coin|perfect_support)$")
    value: int = pydantic.Field(gt=0)


class Mission(Model):
    mission_id: int = pydantic.Field(gt=0)
    match: str = pydantic.Field(pattern="^(costume|year|group)$")
    match_value: str
    condition: str = pydantic.Field(pattern="^(score_s|full_hp|full_combo)$")
    effect: str = pydantic.Field(pattern="^(pt|exp|lp|gold)$")
    value: int = pydantic.Field(gt=0)
    asset_name: str


class Event(Model):
    event_id: int = pydantic.Field(gt=0)
    instance_key: str = pydantic.Field(min_length=1)
    name: str
    version: str = pydantic.Field(min_length=1)
    historical_number: int | None = pydantic.Field(default=None, ge=1)
    start_at: int
    end_at: int
    settle_until: int
    close_at: int
    enabled: bool = False
    source_urls: list[str] = pydantic.Field(min_length=1)
    unresolved: list[str] = pydantic.Field(default_factory=list)
    revision: str = pydantic.Field(min_length=1)
    bgm_id: int = pydantic.Field(gt=0)
    background_asset: str
    banner_asset: str
    navigator_unit_id: int = pydantic.Field(gt=0)
    courses: list[Course] = pydantic.Field(min_length=1, max_length=6)
    lp_factors: list[int] = pydantic.Field(min_length=1)
    score_percent: list[int] = pydantic.Field(min_length=5, max_length=5)
    combo_percent: list[int] = pydantic.Field(min_length=5, max_length=5)
    arrangements: list[shared.Arrangement]
    guests: list[Guest] = pydantic.Field(min_length=1)
    missions: list[Mission]
    rewards: list[shared.Reward]
    rank_rewards: list[shared.RankReward]
    score_ranking: bool = False
    continue_cost: int = pydantic.Field(ge=0)

    @pydantic.model_validator(mode="after")
    def check(self):
        if not self.start_at < self.end_at <= self.settle_until < self.close_at:
            raise ValueError("invalid competition/settlement/claim dates")
        if len({c.course_id for c in self.courses}) != len(self.courses):
            raise ValueError("duplicate course")
        if set(self.lp_factors) - {1, 2, 3, 4} or len(set(self.lp_factors)) != len(self.lp_factors):
            raise ValueError("invalid LP multipliers")
        if any(not 0 <= v <= 1000 for v in self.score_percent + self.combo_percent):
            raise ValueError("invalid rank percentages")
        for values, field in (
            (self.arrangements, "item_id"),
            (self.guests, "unit_id"),
            (self.missions, "mission_id"),
            (self.rewards, "key"),
        ):
            if len({getattr(v, field) for v in values}) != len(values):
                raise ValueError("duplicate configuration key")
        if not self.score_ranking and any(r.metric == "score" for r in self.rank_rewards):
            raise ValueError("score prizes require a score ranking")
        if self.historical_number == 1 and (
            set(c.course_id for c in self.courses) != {1, 2, 3, 4} or self.lp_factors != [1] or self.score_ranking
        ):
            raise ValueError("first CF requires all four original courses, single LP and no score ranking")
        if self.enabled and (
            self.unresolved or any(not s.resource_verified for c in self.courses for pool in c.rounds for s in pool)
        ):
            raise ValueError("unresolved rules or unverified chart resources block activation")
        return self

    @property
    def sha256(self) -> str:
        return digest(self.model_dump())

    def course(self, course_id: int) -> Course:
        for course in self.courses:
            if course.course_id == course_id:
                return course
        raise ValueError("course is not open in this event")

    def phase(self, now: int) -> str:
        if not self.enabled or now < self.start_at or now >= self.close_at:
            return "hidden"
        return "active" if now < self.end_at else "results"


def load(path: pathlib.Path) -> Event:
    return Event.model_validate_json(path.read_text("utf-8"))

import hashlib
import json
import pathlib

import pydantic

from typing import Literal

DISCOUNT_VERSION = "modern_mf_candidate_0.11"
POSITION_PT_VERSION = "modern_mf_candidate_0.12"
DISCOUNTED_VERSIONS = {DISCOUNT_VERSION, POSITION_PT_VERSION}


class Model(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)


class Reward(Model):
    key: str = pydantic.Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_.-]+$")
    threshold: int = pydantic.Field(ge=1)
    kind: Literal["coin", "loveca", "social", "unit", "item", "recovery"]
    item_id: int = pydantic.Field(ge=0)
    amount: int = pydantic.Field(ge=1, le=100000000)


class RankReward(Model):
    metric: Literal["pt", "score"]
    first: int = pydantic.Field(ge=1)
    last: int = pydantic.Field(ge=1)
    reward: Reward


class Song(Model):
    track_id: int = pydantic.Field(ge=1)
    title: str
    attribute: int = pydantic.Field(ge=1, le=3)
    difficulty: int = pydantic.Field(ge=1, le=6)
    live_setting_id: int = pydantic.Field(ge=1)
    live_difficulty_id: int = pydantic.Field(ge=1)
    notes: int = pydantic.Field(ge=1, le=10000)
    score_s: int = pydantic.Field(ge=1)
    score_limits: list[int] = pydantic.Field(default_factory=list, exclude_if=lambda v: not v)
    combo_limits: list[int] = pydantic.Field(default_factory=list, exclude_if=lambda v: not v)

    @pydantic.model_validator(mode="after")
    def validate_limits(self):
        for values, maximum in ((self.score_limits, self.score_s), (self.combo_limits, self.notes)):
            if values and (len(values) != 4 or sorted(values) != values or values[0] < 1 or values[-1] != maximum):
                raise ValueError("invalid chart rank thresholds (C/B/A/S)")
        if bool(self.score_limits) != bool(self.combo_limits):
            raise ValueError("score and combo thresholds must be supplied together")
        return self

    chart_sha256: str = pydantic.Field(pattern=r"^[a-f0-9]{64}$")
    resource_verified: bool = False


class Yell(Model):
    unit_id: int = pydantic.Field(ge=1)
    amount: int = pydantic.Field(ge=0, le=500)
    rank_max_amount: int = pydantic.Field(ge=0, le=500)


class EncoreTier(Model):
    main_count: int = pydantic.Field(ge=1, le=3)
    rate: int = pydantic.Field(ge=0, le=100)
    combo: int = pydantic.Field(ge=0, le=100)
    perfect: int = pydantic.Field(ge=0, le=100)
    minimum_difficulty: int = pydantic.Field(ge=1, le=6)
    minimum_count: int = pydantic.Field(ge=1, le=3)
    additional_combo: int = pydantic.Field(default=0, ge=0, le=100)
    additional_perfect: int = pydantic.Field(default=0, ge=0, le=100)


class Arrangement(Model):
    item_id: int = pydantic.Field(ge=1)
    name: str
    cost: int = pydantic.Field(ge=0)
    effect: Literal["pt", "exp", "coin", "bond", "heal", "perfect_support", "skill", "drop", "score", "guest"]
    value: int = pydantic.Field(ge=0, le=10000)


class Mission(Model):
    mission_id: int = pydantic.Field(ge=1)
    metric: Literal["score", "combo", "perfect", "clear", "score_rank", "combo_rank"]
    target: int = pydantic.Field(ge=1)
    attempts: int = pydantic.Field(ge=1, le=100)
    time_limit: int = pydantic.Field(ge=0)
    pt: int = pydantic.Field(ge=0)
    include_encore: bool

    @pydantic.model_validator(mode="after")
    def validate_rank_target(self):
        if self.metric in ("combo_rank", "score_rank") and self.target > 4:
            raise ValueError("rank targets use C=1, B=2, A=3, S=4")
        return self

    @property
    def description(self) -> str:
        if self.metric in ("combo_rank", "score_rank"):
            label = "COMBO" if self.metric == "combo_rank" else "SCORE"
            return f"{label} 达到 {'CBAS'[self.target - 1]} 级或以上"
        return f"{self.metric} ≥ {self.target}"


class Drop(Model):
    grade: Literal["bronze", "silver", "gold"]
    weight: int = pydantic.Field(ge=1, le=100000)
    reward: Reward
    unit_pool: list[int] = pydantic.Field(default_factory=list, exclude_if=lambda v: not v)

    @pydantic.model_validator(mode="after")
    def validate_pool(self):
        if self.unit_pool and (
            self.reward.kind != "unit"
            or self.reward.item_id != self.unit_pool[0]
            or min(self.unit_pool) < 1
            or len(set(self.unit_pool)) != len(self.unit_pool)
        ):
            raise ValueError("无效的 MF 掉落社员候选名单")
        return self


class Rules(Model):
    version: str
    provenance: Literal["custom_candidate"]
    description: str
    lp: dict[str, int]
    base_pt: dict[str, int]
    exp: dict[str, int]
    coin: dict[str, int]
    bond: dict[str, int]
    count_percent: list[int] = pydantic.Field(min_length=3, max_length=3)
    lp_factors: list[int]
    score_percent: list[int] = pydantic.Field(min_length=5, max_length=5)
    combo_percent: list[int] = pydantic.Field(min_length=5, max_length=5)
    reroll_cost: int = pydantic.Field(ge=0)
    reroll_limit: int = pydantic.Field(ge=0, le=20)
    allow_waiting_yell: bool = False
    max_yell_percent: int = pydantic.Field(ge=100, le=2600)
    arrangements: list[Arrangement]
    guest_rate: int = pydantic.Field(ge=0, le=100)
    guest_pt_percent: int = pydantic.Field(ge=0, le=100)
    song_guest_policy: Literal["six_equal_v1", "festival_2017_v1"] | None = pydantic.Field(
        default=None, exclude_if=lambda v: v is None
    )
    missions: list[Mission] = pydantic.Field(min_length=1)
    mission_table: Literal["ww17_v1"] | None = pydantic.Field(default=None, exclude_if=lambda v: v is None)
    encore_enabled: bool
    encore_counts_for_pt_rank: bool = pydantic.Field(default=False, exclude_if=lambda value: not value)
    encore_tiers: list[EncoreTier]
    drops: list[Drop] = pydantic.Field(min_length=1)
    # Explicit candidate policy: encore is free, uses the last main difficulty and
    # frozen deck, contributes to mission metrics only; no PT/EXP/G/bond/drop/score.
    encore_policy: Literal["free_last_difficulty_mission_only_v1"]
    live_count_add_pt: dict[str, int] = pydantic.Field(default_factory=dict, exclude_if=lambda v: not v)
    position_base_pt: dict[str, list[int]] = pydantic.Field(default_factory=dict, exclude_if=lambda v: not v)
    academy_pt_percent: int | None = pydantic.Field(default=None, ge=0, le=100, exclude_if=lambda v: v is None)
    rounding: Literal["sum_base_then_floor_once_v1", "chart_base_multiply_round_half_up_v2"]
    rank_policy: Literal["pt_and_main_score_competition_no_rank_rewards", "pt_and_main_score_competition_claim"]
    # Retained for hashes of published packages and frozen sessions. Successful lives now share the live reward rule.
    effort_policy: Literal["off", "main_score_times_lp"] = pydantic.Field(
        default="off", exclude_if=lambda v: v == "off"
    )
    failed_main_policy: Literal["zero_rewards_attempt_consumed"]

    @pydantic.model_validator(mode="after")
    def validate_rules(self):
        keys = set(self.lp)
        if self.position_base_pt or self.version == POSITION_PT_VERSION:
            if self.rounding != "chart_base_multiply_round_half_up_v2" or set(self.position_base_pt) != keys:
                raise ValueError("曲位基础 PT 必须覆盖全部难度并使用逐谱面评级")
            for difficulty, row in self.position_base_pt.items():
                if len(row) != 3 or row[0] != self.base_pt.get(difficulty) or any(not 1 <= v <= 1000000 for v in row):
                    raise ValueError("每个难度需要三个有效曲位 PT，首曲须与基础 PT 一致")
        if self.rounding == "chart_base_multiply_round_half_up_v2":
            if set(self.live_count_add_pt) != keys or any(v < 0 for v in self.live_count_add_pt.values()):
                raise ValueError("missing multi-song PT settings")
            if self.count_percent != [100, 100, 100] or self.academy_pt_percent is None:
                raise ValueError("invalid multi-song or academy settings")
        if not keys or not keys <= {str(i) for i in range(1, 7)}:
            raise ValueError("难度配置无效")
        for mapping in [self.lp, self.base_pt, self.exp, self.coin, self.bond]:
            if set(mapping) != keys or any(type(v) is not int or not 0 <= v <= 1000000 for v in mapping.values()):
                raise ValueError("规则难度必须完整且数值非负")
        if any(v <= 0 for v in self.lp.values()) or any(v <= 0 for v in self.base_pt.values()):
            raise ValueError("LP和基础PT必须大于零")
        if (
            not self.lp_factors
            or len(set(self.lp_factors)) != len(self.lp_factors)
            or not set(self.lp_factors) <= {1, 2, 3, 4}
        ):
            raise ValueError("LP倍率只支持1至4")
        if any(not 0 < v <= 1000 for v in self.count_percent + self.score_percent + self.combo_percent):
            raise ValueError("倍率超出允许范围")
        unique(self.arrangements, "item_id")
        unique(self.missions, "mission_id")
        if self.song_guest_policy and (
            self.guest_pt_percent
            or self.academy_pt_percent
            or {d.grade for d in self.drops} != {"bronze", "silver", "gold"}
        ):
            raise ValueError("Per-song support requires all three box grades and zero direct guest PT")
        if self.encore_enabled and {t.main_count for t in self.encore_tiers} != {1, 2, 3}:
            raise ValueError("安可必须覆盖1至3曲")
        return self


class Assets(Model):
    background: str
    banner: str
    title: str
    bgm_id: int = pydantic.Field(ge=0)
    files: dict[str, str]
    binding_verified: bool = False

    @pydantic.model_validator(mode="after")
    def validate_paths(self):
        for path, digest in self.files.items():
            p = pathlib.PurePosixPath(path)
            if p.is_absolute() or ".." in p.parts or "\\" in path or ":" in path or not path.startswith("assets/"):
                raise ValueError("资源路径必须在活动包assets目录内")
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("资源校验值无效")
        if not {self.background, self.banner, self.title} <= set(self.files):
            raise ValueError("缺少背景、入口横幅或标题")
        return self


class Event(Model):
    schema_version: Literal[1] = 1
    instance_id: int = pydantic.Field(ge=1, le=2147483647)
    historical_period: str
    native_test_revision: str | None = pydantic.Field(
        default=None, min_length=1, max_length=64, pattern=r"^[a-z0-9.-]+$", exclude_if=lambda v: v is None
    )
    name: str = pydantic.Field(min_length=1, max_length=100)
    member_category: int = pydantic.Field(ge=1, le=2)
    open_at: int
    start_at: int
    end_at: int
    settle_until: int
    claim_until: int
    close_at: int
    template_version: str
    template_sha256: str
    songs: list[Song] = pydantic.Field(min_length=1, max_length=2000)
    rewards: list[Reward]
    rank_rewards: list[RankReward] = pydantic.Field(default_factory=list)
    yell: list[Yell]
    assets: Assets

    @pydantic.model_validator(mode="after")
    def validate_event(self):
        if (
            not 0
            <= self.open_at
            <= self.start_at
            < self.end_at
            <= self.settle_until
            <= self.claim_until
            <= self.close_at
        ):
            raise ValueError("活动时间顺序无效；日期需带时区")
        unique(self.songs, "live_setting_id")
        unique(self.songs, "live_difficulty_id")
        unique(self.rewards, "key")
        unique(self.yell, "unit_id")
        for metric in ("pt", "score"):
            prizes = [r for r in self.rank_rewards if r.metric == metric]
            unique([r.reward for r in prizes], "key")
            end = 0
            for first, last in sorted({(r.first, r.last) for r in prizes}):
                if first > last or first <= end:
                    raise ValueError("排名奖励区间倒置或重叠")
                end = last
        seen = set()
        for song in self.songs:
            key = song.track_id, song.difficulty
            if key in seen:
                raise ValueError("同一歌曲和难度只能有一张明确谱面")
            seen.add(key)
        return self


def unique(values: list, field: str) -> None:
    keys = [getattr(v, field) for v in values]
    if len(keys) != len(set(keys)):
        raise ValueError(f"重复或冲突的{field}")


def digest(value: dict | Model) -> str:
    if isinstance(value, Model):
        value = value.model_dump(mode="json")
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


class Package:
    def __init__(self, event: Event, rules: Rules):
        self.event = event.model_copy(deep=True)
        self.rules = rules.model_copy(deep=True)
        if event.template_version != rules.version or event.template_sha256 != digest(rules):
            raise ValueError("模板版本或校验值不匹配")
        if rules.rounding == "chart_base_multiply_round_half_up_v2" and any(not s.score_limits for s in event.songs):
            raise ValueError("the chart-based template requires score and combo master values")
        by_attribute = {s.attribute for s in event.songs}
        for attribute in by_attribute:
            for difficulty in rules.lp:
                tracks = {
                    s.track_id for s in event.songs if s.attribute == attribute and str(s.difficulty) == difficulty
                }
                needed = 4 if rules.encore_enabled else 3
                if len(tracks) < needed:
                    raise ValueError(f"属性{attribute}难度{difficulty}至少需要{needed}首不同歌曲（含安可余量）")
        if any(str(s.difficulty) not in rules.lp for s in event.songs):
            raise ValueError("歌池难度没有对应规则")
        if event.rank_rewards and rules.rank_policy != "pt_and_main_score_competition_claim":
            raise ValueError("排名奖励需要启用领奖模板")
        self.sha256 = digest(self.snapshot())

    def snapshot(self) -> dict:
        event = self.event.model_dump()
        if not self.event.rank_rewards:
            event.pop("rank_rewards")  # Preserve the digest of 0.1 packages.
        return {"event": event, "rules": self.rules.model_dump()}

    def can_replace_guest_template(self, previous: "Package") -> bool:
        # A running event can publish its first cheer roster without resetting progress.
        # All other changes must still pass the normal template checks.
        if self.event.yell and not previous.event.yell:
            without_cheer = Package(self.event.model_copy(update={"yell": []}), self.rules)
            return without_cheer.sha256 == previous.sha256 or without_cheer.can_replace_guest_template(previous)
        versions = {(p.rules.version, p.rules.song_guest_policy) for p in (self, previous)}
        base = ("modern_mf_candidate_0.3", None)
        guests = ("modern_mf_candidate_0.4", "six_equal_v1")
        box_versions = {("modern_mf_candidate_0.5", "six_equal_v1"), ("modern_mf_candidate_0.6", "six_equal_v1")}
        weighted = ("modern_mf_candidate_0.7", "festival_2017_v1")
        encore = ("modern_mf_candidate_0.8", "festival_2017_v1")
        redraw = ("modern_mf_candidate_0.9", "festival_2017_v1")
        mission_version = ("modern_mf_candidate_0.10", "festival_2017_v1")
        discount = (DISCOUNT_VERSION, "festival_2017_v1")
        if (POSITION_PT_VERSION, "festival_2017_v1") in versions:
            if len(versions) != 2:
                return False
            modern, other = (self, previous) if self.rules.version == POSITION_PT_VERSION else (previous, self)
            prior_rules = modern.rules.model_copy(update=dict(version=DISCOUNT_VERSION, position_base_pt={}))
            prior_event = modern.event.model_copy(
                update=dict(template_version=DISCOUNT_VERSION, template_sha256=digest(prior_rules))
            )
            prior = Package(prior_event, prior_rules)
            return prior.sha256 == other.sha256 or prior.can_replace_guest_template(other)
        if discount in versions:
            if len(versions) != 2:
                return False
            modern, other = (self, previous) if self.rules.version == DISCOUNT_VERSION else (previous, self)
            # Reconstruct the preceding template and reuse the existing rules for older versions.
            arrangements = [a.model_copy(update={"cost": a.cost * 10}) for a in modern.rules.arrangements]
            prior_rules = modern.rules.model_copy(
                update=dict(
                    version=mission_version[0], reroll_cost=modern.rules.reroll_cost * 10, arrangements=arrangements
                )
            )
            prior_event = modern.event.model_copy(
                update=dict(template_version=mission_version[0], template_sha256=digest(prior_rules))
            )
            prior = Package(prior_event, prior_rules)
            return prior.sha256 == other.sha256 or prior.can_replace_guest_template(other)
        if mission_version in versions:
            if len(versions) != 2:
                return False
            modern, other = (self, previous) if self.rules.version == mission_version[0] else (previous, self)
            if modern.rules.mission_table != "ww17_v1" or other.rules.mission_table is not None:
                return False
            prior_rules = modern.rules.model_copy(update=dict(version=redraw[0], mission_table=None))
            prior_event = modern.event.model_copy(
                update=dict(template_version=redraw[0], template_sha256=digest(prior_rules))
            )
            prior = Package(prior_event, prior_rules)
            return prior.sha256 == other.sha256 or prior.can_replace_guest_template(other)
        if len(versions) != 2 or not versions <= {base, guests, weighted, encore, redraw} | box_versions:
            return False
        event_fields = {"template_version", "template_sha256"}
        guest_fields = {"version"}
        if base in versions:
            guest_fields.update({"song_guest_policy", "guest_rate", "guest_pt_percent", "academy_pt_percent"})
        if redraw in versions:
            guest_fields.add("reroll_limit")
        if versions & {encore, redraw} and not versions <= {encore, redraw}:
            guest_fields.add("encore_counts_for_pt_rank")
        weighted_versions = {weighted, encore, redraw}
        if versions & weighted_versions and not versions <= weighted_versions:
            guest_fields.update({"song_guest_policy", "guest_rate"})
        same_box_pool = weighted_versions | {("modern_mf_candidate_0.6", "six_equal_v1")}
        if not versions <= same_box_pool and versions & (box_versions | weighted_versions):
            guest_fields.add("drops")
        return self.event.model_dump(exclude=event_fields) == previous.event.model_dump(exclude=event_fields) and (
            self.rules.model_dump(exclude=guest_fields) == previous.rules.model_dump(exclude=guest_fields)
        )

    @classmethod
    def restore(cls, data: dict):
        return cls(Event.model_validate(data["event"]), Rules.model_validate(data["rules"]))

    def phase(self, now: int) -> str:
        e = self.event
        if now < e.open_at:
            return "hidden"
        if now < e.start_at:
            return "preview"
        if now < e.end_at:
            return "active"
        if now < e.settle_until:
            return "settlement"
        if now < e.claim_until:
            return "results"
        if now < e.close_at:
            return "closed_rewards"
        return "hidden"
